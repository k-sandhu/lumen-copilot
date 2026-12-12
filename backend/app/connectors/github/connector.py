"""GitHub connector — read-only sync, ACL mirroring & incremental cursor.

Implements Issue #1126 following ADR-0004 (plain httpx, domain types only) and
ADR-0019 (managed OAuth, ``acl_enforced`` mirroring, page-shaped incremental
sync with active container-cascade invalidation).

Capabilities (auto-discovered off :class:`GitHubConnector`):

* ``oauth_spec()`` — GitHub OAuth 2.0 endpoints + fixed pinned host allowlist
  (``github.com``, ``api.github.com``, ``raw.githubusercontent.com``);
* ``fetch_account_email(http)`` — post-exchange identity probe (``/user`` +
  ``/user/emails``);
* ``sync(source, run)`` — full enumeration of selected repositories (code/docs
  files, issues, PRs with comments and GitHub deep links), capturing the
  baseline cursor **before** enumeration;
* ``fetch_changes(source, cursor, run)`` — incremental replay using per-repo
  commit SHA comparisons + ISO ``since`` timestamp cursor, with repo-level ACL
  cascade invalidation (``stale_scope_ids`` + budget-bounded re-examination +
  ``integrity=INCOMPLETE`` fail-closed escape hatch);
* ``map_acl(raw, ctx)`` — pure, fail-closed repository collaborator & org-team
  permission mapper (:mod:`app.connectors.github.acl`).
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

import httpx

from app.connectors.base import (
    AclMappingContext,
    ConnectorConfigError,
    ConnectorError,
    ConnectorHealth,
    ConnectorRun,
    CursorExpiredError,
    FetchedDoc,
    FullSyncResult,
    PageIntegrity,
    SourceAcl,
    SyncPage,
)
from app.connectors.github import api
from app.connectors.github.acl import CONTENT_READ_ROLES
from app.connectors.github.acl import map_acl as _map_acl_impl
from app.connectors.oauth import OAuthSpec
from app.core.logging import get_logger
from app.domain.entities import Source

_CURSOR_PREFIX = "gh-v1:"
_CURSOR_VERSION = 1

_ORG_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9_./-]{1,255}$")

_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "org",
        "repos",
        "branch",
        "include_code",
        "include_issues",
        "include_prs",
        "direct_only",
        "collection_id",
    }
)

# Regular file modes in git trees. Symlinks ("120000") and submodules
# ("160000") are explicitly excluded to prevent symlink bombs and traversal.
_REGULAR_FILE_MODES = frozenset({"100644", "100755"})

_IGNORED_DIR_SEGMENTS = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
    }
)

_BINARY_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".bmp",
        ".tiff",
        ".tif",
        ".svgz",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".tgz",
        ".bz2",
        ".xz",
        ".7z",
        ".rar",
        ".exe",
        ".dll",
        ".so",
        ".dylib",
        ".bin",
        ".wasm",
        ".pyc",
        ".pyo",
        ".class",
        ".jar",
        ".war",
        ".o",
        ".a",
        ".lib",
        ".mp3",
        ".mp4",
        ".wav",
        ".avi",
        ".mov",
        ".mkv",
        ".woff",
        ".woff2",
        ".ttf",
        ".eot",
        ".otf",
        ".sqlite",
        ".db",
        ".parquet",
        ".lockb",
    }
)

_TEXT_EXTENSIONS = frozenset(
    {
        ".md",
        ".markdown",
        ".mdx",
        ".rst",
        ".txt",
        ".adoc",
        ".org",
        ".tex",
        ".csv",
        ".tsv",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".conf",
        ".xml",
        ".properties",
        ".hcl",
        ".tf",
        ".tfvars",
        ".graphql",
        ".gql",
        ".proto",
        ".sql",
        ".py",
        ".pyi",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".kts",
        ".scala",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".hpp",
        ".cs",
        ".rb",
        ".php",
        ".swift",
        ".m",
        ".sh",
        ".bash",
        ".zsh",
        ".ps1",
        ".psm1",
        ".bat",
        ".cmd",
        ".html",
        ".htm",
        ".css",
        ".scss",
        ".sass",
        ".less",
        ".vue",
        ".svelte",
        ".lua",
        ".r",
        ".jl",
        ".ex",
        ".exs",
        ".erl",
        ".hs",
        ".ml",
        ".mli",
        ".clj",
        ".cljs",
        ".dart",
        ".zig",
        ".nim",
        ".pl",
        ".pm",
        ".gradle",
        ".cmake",
        ".mk",
        ".nix",
        ".sol",
        ".example",
    }
)

_TEXT_FILENAMES = frozenset(
    {
        "readme",
        "license",
        "copying",
        "changelog",
        "contributing",
        "authors",
        "notice",
        "makefile",
        "dockerfile",
        "procfile",
        "justfile",
        "jenkinsfile",
        "codeowners",
        ".gitignore",
        ".editorconfig",
        ".dockerignore",
        ".env.example",
    }
)

# Bounded ACL retry attempts per repo (fail closed on persistent failure).
_ACL_FETCH_ATTEMPTS = 2
# Maximum files ingested from a single repo during full sync (tree-bomb guard).
_MAX_FILES_PER_REPO = 5000
# Cascade re-examination budget per incremental run (ADR-0019 §3).
_CASCADE_REFETCH_BUDGET = 200
# Maximum non-printable control-byte ratio before treating bytes as binary.
_MAX_CONTROL_RATIO = 0.10


@dataclass(frozen=True, slots=True)
class _GitHubConfig:
    org: str | None
    repos: tuple[str, ...]
    branch: str | None
    include_code: bool
    include_issues: bool
    include_prs: bool
    direct_only: bool


@dataclass(slots=True)
class _EmailCache:
    """Call-local memo of GitHub login -> resolved email (never module-scoped)."""

    by_login: dict[str, str | None] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _RepoAclSnapshot:
    raw: dict[str, object]
    acl_hash: str
    source_acl: SourceAcl


class _AclUnavailable(Exception):
    """Repository permissions could not be fetched this run (fail closed)."""


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _validate_repo_slug(raw: object) -> str:
    if not isinstance(raw, str):
        raise ConnectorConfigError(
            "each entry in repos must be an 'owner/repo' string",
            code="invalid_config",
        )
    slug = raw.strip()
    if "/" not in slug or slug.count("/") != 1:
        raise ConnectorConfigError(
            f"invalid repository slug {raw!r}; expected 'owner/repo'",
            code="invalid_config",
        )
    owner, repo = slug.split("/", 1)
    if (
        not _ORG_RE.match(owner)
        or not _REPO_SEGMENT_RE.match(repo)
        or repo in {".", ".."}
        or ".." in repo
    ):
        raise ConnectorConfigError(
            f"invalid repository slug {raw!r}; expected 'owner/repo'",
            code="invalid_config",
        )
    return f"{owner}/{repo}"


def _parse_config(config: Mapping[str, object]) -> _GitHubConfig:
    unknown = sorted(k for k in config if k not in _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(
            f"unknown github config field(s): {', '.join(unknown)}",
            code="invalid_config",
        )

    raw_org = config.get("org")
    org: str | None = None
    if raw_org is not None:
        if not isinstance(raw_org, str) or not _ORG_RE.match(raw_org.strip()):
            raise ConnectorConfigError(
                "github org must be a valid organization name",
                code="invalid_config",
            )
        org = raw_org.strip()

    raw_repos = config.get("repos")
    repos: list[str] = []
    if raw_repos is not None:
        if not isinstance(raw_repos, list):
            raise ConnectorConfigError(
                "github repos must be a list of 'owner/repo' strings",
                code="invalid_config",
            )
        seen_lower: set[str] = set()
        for item in raw_repos:
            slug = _validate_repo_slug(item)
            folded = slug.casefold()
            if folded not in seen_lower:
                seen_lower.add(folded)
                repos.append(slug)

    if org is None and not repos:
        raise ConnectorConfigError(
            "github config requires 'org' or a non-empty 'repos' list",
            code="invalid_config",
        )

    raw_branch = config.get("branch")
    branch: str | None = None
    if raw_branch is not None:
        if (
            not isinstance(raw_branch, str)
            or not _BRANCH_RE.match(raw_branch.strip())
            or ".." in raw_branch
        ):
            raise ConnectorConfigError(
                "github branch must be a valid branch name",
                code="invalid_config",
            )
        branch = raw_branch.strip()

    bool_values: dict[str, bool] = {}
    for key, default in (
        ("include_code", True),
        ("include_issues", True),
        ("include_prs", True),
        ("direct_only", False),
    ):
        val = config.get(key, default)
        if not isinstance(val, bool):
            raise ConnectorConfigError(
                f"github {key} must be a boolean",
                code="invalid_config",
            )
        bool_values[key] = val

    if not (
        bool_values["include_code"] or bool_values["include_issues"] or bool_values["include_prs"]
    ):
        raise ConnectorConfigError(
            "at least one of include_code, include_issues, or include_prs must be true",
            code="invalid_config",
        )

    return _GitHubConfig(
        org=org,
        repos=tuple(sorted(repos, key=str.casefold)),
        branch=branch,
        include_code=bool_values["include_code"],
        include_issues=bool_values["include_issues"],
        include_prs=bool_values["include_prs"],
        direct_only=bool_values["direct_only"],
    )


def _is_safe_path(path: str) -> bool:
    """Reject empty, absolute, backslash, NUL, or path-traversal repo paths."""
    if not path or path.startswith("/") or "\\" in path or "\x00" in path:
        return False
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return False
    if any(part in _IGNORED_DIR_SEGMENTS for part in parts[:-1]):
        return False
    return True


def _is_eligible_text_path(path: str) -> bool:
    if not _is_safe_path(path):
        return False
    basename = posixpath.basename(path)
    lower_name = basename.casefold()
    if lower_name in _TEXT_FILENAMES:
        return True
    _, ext = posixpath.splitext(lower_name)
    if ext in _BINARY_EXTENSIONS:
        return False
    if ext in _TEXT_EXTENSIONS:
        return True
    # Common extensionless docs like README.rst already match _TEXT_EXTENSIONS;
    # prefix check for README* / LICENSE* / Dockerfile*.
    for prefix in ("readme", "license", "dockerfile", "makefile"):
        if lower_name.startswith(prefix) and ext == "":
            return True
    return False


def _decode_text_if_not_binary(payload: bytes) -> str | None:
    """Decode UTF-8 text or return ``None`` if the payload looks binary."""
    if not payload:
        return ""
    if b"\x00" in payload:
        return None
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return None
    # Count suspicious ASCII control characters (excluding \t, \n, \r, \f, \b).
    control_count = sum(
        1 for ch in text if ord(ch) < 32 and ch not in {"\t", "\n", "\r", "\f", "\b"}
    )
    if len(text) > 0 and (control_count / len(text)) > _MAX_CONTROL_RATIO:
        return None
    return text


def _safe_github_url(candidate: object, fallback: str) -> str:
    if isinstance(candidate, str) and candidate.startswith("https://github.com/"):
        return candidate
    return fallback


def _file_external_id(full_name: str, path: str) -> str:
    return f"github:file:{full_name}:{path}"


def _issue_external_id(full_name: str, number: int) -> str:
    return f"github:issue:{full_name}#{number}"


def _pr_external_id(full_name: str, number: int) -> str:
    return f"github:pr:{full_name}#{number}"


def _repo_scope_id(full_name: str) -> str:
    return f"repo:{full_name}"


def _file_deep_link(full_name: str, commit_sha: str, path: str, text: str) -> str:
    line_count = len(text.splitlines())
    base = f"{api.HTML_BASE}/{full_name}/blob/{commit_sha}/{path}"
    if line_count > 0:
        return f"{base}#L1-L{line_count}"
    return base


def _effective_collaborator_role(entry: Mapping[str, Any]) -> str | None:
    perms = entry.get("permissions")
    if isinstance(perms, Mapping):
        if perms.get("pull") is False:
            return None
        for role in ("admin", "maintain", "push", "triage", "pull"):
            if perms.get(role) is True:
                return role
    role_name = entry.get("role_name")
    if isinstance(role_name, str) and role_name.casefold() in CONTENT_READ_ROLES:
        return role_name.casefold()
    permission = entry.get("permission")
    if isinstance(permission, str) and permission.casefold() in CONTENT_READ_ROLES:
        return permission.casefold()
    return None


def _hash_acl(raw_acl: Mapping[str, object]) -> str:
    canonical = json.dumps(raw_acl, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _encode_cursor(
    *,
    since: str,
    repos: Mapping[str, dict[str, Any]],
) -> str:
    payload = {
        "v": _CURSOR_VERSION,
        "since": since,
        "repos": {key: repos[key] for key in sorted(repos)},
    }
    return _CURSOR_PREFIX + json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _decode_cursor(cursor: str) -> tuple[str, dict[str, dict[str, Any]]]:
    """Decode and validate a stored cursor; raise :class:`CursorExpiredError` if invalid."""
    if not isinstance(cursor, str) or not cursor.startswith(_CURSOR_PREFIX):
        raise CursorExpiredError("github cursor missing version prefix")
    try:
        data = json.loads(cursor[len(_CURSOR_PREFIX) :])
    except ValueError as exc:
        raise CursorExpiredError("github cursor is malformed JSON") from exc
    if not isinstance(data, dict) or data.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("github cursor version unsupported")
    since = data.get("since")
    if not isinstance(since, str) or _parse_iso(since) is None:
        raise CursorExpiredError("github cursor missing valid timestamp")
    raw_repos = data.get("repos")
    if not isinstance(raw_repos, dict):
        raise CursorExpiredError("github cursor missing repos map")
    repos: dict[str, dict[str, Any]] = {}
    for name, state in raw_repos.items():
        if not isinstance(name, str) or not isinstance(state, dict):
            raise CursorExpiredError("github cursor repo state malformed")
        repos[name] = dict(state)
    return since, repos


def _format_issue_text(
    full_name: str,
    issue: Mapping[str, Any],
    comments: list[dict[str, Any]],
) -> str:
    number = issue.get("number", "")
    title = str(issue.get("title") or "")
    state = str(issue.get("state") or "open")
    user = issue.get("user")
    author = (
        str(user.get("login")) if isinstance(user, Mapping) and user.get("login") else "unknown"
    )
    raw_labels = issue.get("labels")
    labels = [
        str(lbl["name"])
        for lbl in (raw_labels if isinstance(raw_labels, list) else [])
        if isinstance(lbl, Mapping) and isinstance(lbl.get("name"), str)
    ]
    body = str(issue.get("body") or "").strip()
    lines = [
        f"# Issue #{number}: {title}",
        f"Repository: {full_name}",
        f"State: {state}",
        f"Author: @{author}",
    ]
    if labels:
        lines.append(f"Labels: {', '.join(labels)}")
    if body:
        lines.extend(["", body])
    if comments:
        lines.extend(["", "## Comments"])
        for comment in comments:
            c_user = comment.get("user")
            c_author = (
                str(c_user.get("login"))
                if isinstance(c_user, Mapping) and c_user.get("login")
                else "unknown"
            )
            c_time = str(comment.get("created_at") or "")
            c_url = str(comment.get("html_url") or "")
            c_body = str(comment.get("body") or "").strip()
            header = f"### @{c_author}"
            if c_time:
                header += f" ({c_time})"
            if c_url:
                header += f" — {c_url}"
            lines.extend(["", header, c_body])
    return "\n".join(lines).strip()


def _format_pr_text(
    full_name: str,
    pr: Mapping[str, Any],
    issue_comments: list[dict[str, Any]],
    review_comments: list[dict[str, Any]],
) -> str:
    number = pr.get("number", "")
    title = str(pr.get("title") or "")
    state = "merged" if pr.get("merged_at") else str(pr.get("state") or "open")
    user = pr.get("user")
    author = (
        str(user.get("login")) if isinstance(user, Mapping) and user.get("login") else "unknown"
    )
    head = pr.get("head")
    base = pr.get("base")
    head_ref = str(head.get("ref")) if isinstance(head, Mapping) and head.get("ref") else ""
    base_ref = str(base.get("ref")) if isinstance(base, Mapping) and base.get("ref") else ""
    body = str(pr.get("body") or "").strip()
    lines = [
        f"# Pull Request #{number}: {title}",
        f"Repository: {full_name}",
        f"State: {state}",
        f"Author: @{author}",
    ]
    if head_ref and base_ref:
        lines.append(f"Branches: {head_ref} -> {base_ref}")
    if body:
        lines.extend(["", body])
    if issue_comments:
        lines.extend(["", "## Conversation Comments"])
        for comment in issue_comments:
            c_user = comment.get("user")
            c_author = (
                str(c_user.get("login"))
                if isinstance(c_user, Mapping) and c_user.get("login")
                else "unknown"
            )
            c_url = str(comment.get("html_url") or "")
            c_body = str(comment.get("body") or "").strip()
            header = f"### @{c_author}" + (f" — {c_url}" if c_url else "")
            lines.extend(["", header, c_body])
    if review_comments:
        lines.extend(["", "## Review Comments"])
        for comment in review_comments:
            c_user = comment.get("user")
            c_author = (
                str(c_user.get("login"))
                if isinstance(c_user, Mapping) and c_user.get("login")
                else "unknown"
            )
            path = str(comment.get("path") or "")
            line = comment.get("line") or comment.get("original_line")
            loc = f"{path}:{line}" if path and line else path
            c_url = str(comment.get("html_url") or "")
            c_body = str(comment.get("body") or "").strip()
            header = f"### @{c_author}"
            if loc:
                header += f" on `{loc}`"
            if c_url:
                header += f" — {c_url}"
            lines.extend(["", header, c_body])
    return "\n".join(lines).strip()


def _fallback_ctx(ctx: AclMappingContext | None) -> AclMappingContext:
    """Fail closed when no identity snapshot is attached (allocated per call)."""
    if ctx is not None:
        return ctx
    return AclMappingContext(
        email_to_user_id=MappingProxyType({}),
        evaluated_at=datetime.fromtimestamp(0, tz=UTC),
    )


def _tracked_ids_from_state(full_name: str, state: Mapping[str, Any]) -> set[str]:
    deleted: set[str] = set()
    files = state.get("files")
    if isinstance(files, list):
        for path in files:
            if isinstance(path, str):
                deleted.add(_file_external_id(full_name, path))
    issues = state.get("issues")
    if isinstance(issues, list):
        for num in issues:
            if isinstance(num, int):
                deleted.add(_issue_external_id(full_name, num))
    prs = state.get("prs")
    if isinstance(prs, list):
        for num in prs:
            if isinstance(num, int):
                deleted.add(_pr_external_id(full_name, num))
    return deleted


@dataclass(frozen=True, eq=False, repr=False)
class GitHubConnector:
    """Managed read-only GitHub connector (issue #1126, ADR-0019)."""

    name = "github"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalize GitHub source config into portable JSON (INV-8)."""
        cfg = _parse_config(config)
        normalized: dict[str, object] = {
            "include_code": cfg.include_code,
            "include_issues": cfg.include_issues,
            "include_prs": cfg.include_prs,
            "direct_only": cfg.direct_only,
        }
        if cfg.org is not None:
            normalized["org"] = cfg.org
        if cfg.repos:
            normalized["repos"] = list(cfg.repos)
        if cfg.branch is not None:
            normalized["branch"] = cfg.branch
        return normalized

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """GitHub OAuth 2.0 endpoints + fixed pinned host set (ADR-0019)."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://github.com/login/oauth/authorize",
            token_url="https://github.com/login/oauth/access_token",
            scopes=("repo", "read:org", "read:user", "user:email"),
            client_id=get_settings().github_oauth_client_id,
            client_secret=get_settings().github_oauth_client_secret,
            allowed_hosts=(
                "github.com",
                "api.github.com",
                "raw.githubusercontent.com",
            ),
            extra_token_headers={"Accept": "application/json"},
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange identity probe (``/user`` + verified ``/user/emails``)."""
        return await api.fetch_viewer_email(http)

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed GitHub repository permission mapper (see ``acl.py``)."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Bounded token-validity probe against ``/user`` (never raises)."""
        try:
            email = await api.fetch_viewer_email(run.http)
        except Exception as exc:  # noqa: BLE001 — probe faults return unhealthy
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=email)

    # --- internal helpers ----------------------------------------------------

    @classmethod
    async def _resolve_target_repos(
        cls, http: httpx.AsyncClient, cfg: _GitHubConfig
    ) -> list[tuple[str, str, dict[str, Any] | None]]:
        """Resolve ``(owner, repo, meta_or_none)`` tuples for the configured scope."""
        by_key: dict[str, tuple[str, str, dict[str, Any] | None]] = {}
        if cfg.org is not None:
            org_repos = await api.list_org_repos(http, cfg.org)
            for entry in org_repos:
                full = entry.get("full_name")
                if not isinstance(full, str) or "/" not in full:
                    continue
                owner, repo_name = full.split("/", 1)
                by_key[full.casefold()] = (owner, repo_name, entry)
        for slug in cfg.repos:
            folded = slug.casefold()
            if folded in by_key:
                continue
            owner, repo_name = slug.split("/", 1)
            meta = await api.get_repo(http, owner, repo_name)
            by_key[folded] = (owner, repo_name, meta)
        return [by_key[k] for k in sorted(by_key)]

    @classmethod
    async def _resolve_user_email(
        cls,
        http: httpx.AsyncClient,
        entry: Mapping[str, Any],
        *,
        cache: _EmailCache,
    ) -> str | None:
        inline = entry.get("email")
        if isinstance(inline, str) and inline.strip():
            return inline.strip()
        login = entry.get("login")
        if not isinstance(login, str) or not login.strip():
            return None
        key = login.strip().casefold()
        if key in cache.by_login:
            return cache.by_login[key]
        try:
            profile = await api.get_user(http, login.strip())
        except ConnectorError:
            cache.by_login[key] = None
            return None
        email = profile.get("email") if isinstance(profile, Mapping) else None
        resolved = email.strip() if isinstance(email, str) and email.strip() else None
        cache.by_login[key] = resolved
        return resolved

    @classmethod
    async def _fetch_repo_acl(
        cls,
        http: httpx.AsyncClient,
        owner: str,
        repo: str,
        repo_meta: Mapping[str, Any],
        *,
        direct_only: bool,
        ctx: AclMappingContext | None,
        cache: _EmailCache,
    ) -> _RepoAclSnapshot:
        """Build the repository's mirrored ACL snapshot (fail closed on error)."""
        full_name = f"{owner}/{repo}"
        scope_ids: set[str] = {_repo_scope_id(full_name)}
        owner_obj = repo_meta.get("owner")
        org_login: str | None = None
        if isinstance(owner_obj, Mapping) and owner_obj.get("type") == "Organization":
            raw_org = owner_obj.get("login")
            if isinstance(raw_org, str) and raw_org:
                org_login = raw_org
                scope_ids.add(f"org:{org_login}")

        is_public = (
            repo_meta.get("private") is False and repo_meta.get("visibility", "public") == "public"
        )
        if is_public:
            raw_acl: dict[str, object] = {
                "private": False,
                "direct_only": direct_only,
                "permissions": [{"type": "anyone", "role": "pull"}],
            }
            principals = cls.map_acl(raw_acl, _fallback_ctx(ctx))
            return _RepoAclSnapshot(
                raw=raw_acl,
                acl_hash=_hash_acl(raw_acl),
                source_acl=SourceAcl(principals=principals, scope_ids=frozenset(scope_ids)),
            )

        # Private / internal / unknown visibility: MUST fetch collaborators.
        collaborators: list[dict[str, Any]] | None = None
        for attempt in range(_ACL_FETCH_ATTEMPTS):
            try:
                collaborators = await api.list_collaborators(http, owner, repo)
                break
            except ConnectorError as exc:
                if attempt == _ACL_FETCH_ATTEMPTS - 1:
                    get_logger(__name__).warning(
                        "github.acl_fetch_failed",
                        repo=full_name,
                        code=exc.code,
                    )
                    raise _AclUnavailable(full_name) from exc
        if collaborators is None:
            raise _AclUnavailable(full_name)

        entries: list[dict[str, object]] = []
        for collab in collaborators:
            role = _effective_collaborator_role(collab)
            if role is None:
                continue
            email = await cls._resolve_user_email(http, collab, cache=cache)
            if email is None:
                continue
            entries.append(
                {
                    "type": "user",
                    "role": role,
                    "email": email,
                    "inherited": False,
                }
            )

        # Fetch org teams (returns [] on 404 for personal repos; error fails closed).
        try:
            teams = await api.list_repo_teams(http, owner, repo)
        except ConnectorError as exc:
            get_logger(__name__).warning(
                "github.team_acl_fetch_failed",
                repo=full_name,
                code=exc.code,
            )
            raise _AclUnavailable(full_name) from exc

        for team in teams:
            team_role = _effective_collaborator_role(team)
            slug = team.get("slug")
            if team_role is None or not isinstance(slug, str) or not slug:
                continue
            entries.append(
                {
                    "type": "team",
                    "role": team_role,
                    "slug": slug,
                    "org": org_login or owner,
                }
            )
            if direct_only:
                continue
            team_org = org_login or owner
            try:
                members = await api.list_team_members(http, team_org, slug)
            except ConnectorError as exc:
                # Fail closed for this team: keep unexpanded team entry (grants nobody).
                get_logger(__name__).info(
                    "github.team_members_unavailable",
                    repo=full_name,
                    team=slug,
                    code=exc.code,
                )
                continue
            for member in members:
                member_email = await cls._resolve_user_email(http, member, cache=cache)
                if member_email is None:
                    continue
                entries.append(
                    {
                        "type": "user",
                        "role": team_role,
                        "email": member_email,
                        "inherited": True,
                        "team": slug,
                    }
                )

        # Canonical sort so acl_hash is stable across syncs.
        entries.sort(
            key=lambda e: (
                str(e.get("type", "")),
                str(e.get("email", "")),
                str(e.get("slug", "")),
                str(e.get("role", "")),
                bool(e.get("inherited", False)),
            )
        )
        raw_acl = {
            "private": True,
            "direct_only": direct_only,
            "permissions": entries,
        }
        principals = cls.map_acl(raw_acl, _fallback_ctx(ctx))
        return _RepoAclSnapshot(
            raw=raw_acl,
            acl_hash=_hash_acl(raw_acl),
            source_acl=SourceAcl(principals=principals, scope_ids=frozenset(scope_ids)),
        )

    @classmethod
    async def _fetch_tree_file(
        cls,
        http: httpx.AsyncClient,
        owner: str,
        repo: str,
        commit_sha: str,
        entry: Mapping[str, Any],
        *,
        source_acl: SourceAcl,
        cap: int,
        modified_at: datetime | None,
    ) -> FetchedDoc | None:
        """Fetch and validate one git tree blob entry, or ``None`` if skipped."""
        full_name = f"{owner}/{repo}"
        if entry.get("type") != "blob":
            return None
        mode = entry.get("mode")
        if mode not in _REGULAR_FILE_MODES:
            # Explicitly skips symlinks ("120000") and submodules ("160000").
            get_logger(__name__).info(
                "github.skip_non_regular_mode",
                repo=full_name,
                path=entry.get("path"),
                mode=mode,
            )
            return None
        path = entry.get("path")
        blob_sha = entry.get("sha")
        if not isinstance(path, str) or not isinstance(blob_sha, str) or not blob_sha:
            return None
        if not _is_eligible_text_path(path):
            return None
        declared_size = entry.get("size")
        if isinstance(declared_size, int) and declared_size > cap:
            get_logger(__name__).info(
                "github.skip_oversize",
                repo=full_name,
                path=path,
                size=declared_size,
            )
            return None
        payload = await api.get_blob(http, owner, repo, blob_sha, max_bytes=cap)
        if payload is None:
            get_logger(__name__).info("github.skip_oversize", repo=full_name, path=path)
            return None
        text = _decode_text_if_not_binary(payload)
        if text is None:
            get_logger(__name__).info("github.skip_binary", repo=full_name, path=path)
            return None
        return FetchedDoc(
            title=f"{full_name}/{path}",
            text=text,
            url=_file_deep_link(full_name, commit_sha, path, text),
            external_id=_file_external_id(full_name, path),
            modified_at=modified_at,
            acl=source_acl,
        )

    @classmethod
    async def _fetch_issue_doc(
        cls,
        http: httpx.AsyncClient,
        owner: str,
        repo: str,
        issue: Mapping[str, Any],
        *,
        source_acl: SourceAcl,
    ) -> FetchedDoc | None:
        number = issue.get("number")
        if not isinstance(number, int):
            return None
        full_name = f"{owner}/{repo}"
        comments: list[dict[str, Any]] = []
        comment_count = issue.get("comments")
        if isinstance(comment_count, int) and comment_count > 0:
            comments = await api.list_issue_comments(http, owner, repo, number)
        title_str = str(issue.get("title") or f"Issue #{number}")
        url = _safe_github_url(
            issue.get("html_url"), f"{api.HTML_BASE}/{full_name}/issues/{number}"
        )
        return FetchedDoc(
            title=f"[{full_name}#{number}] {title_str}",
            text=_format_issue_text(full_name, issue, comments),
            url=url,
            external_id=_issue_external_id(full_name, number),
            modified_at=_parse_iso(issue.get("updated_at")),
            acl=source_acl,
        )

    @classmethod
    async def _fetch_pr_doc(
        cls,
        http: httpx.AsyncClient,
        owner: str,
        repo: str,
        pr: Mapping[str, Any],
        *,
        source_acl: SourceAcl,
    ) -> FetchedDoc | None:
        number = pr.get("number")
        if not isinstance(number, int):
            return None
        full_name = f"{owner}/{repo}"
        issue_comments = await api.list_issue_comments(http, owner, repo, number)
        review_comments = await api.list_pr_review_comments(http, owner, repo, number)
        title_str = str(pr.get("title") or f"PR #{number}")
        url = _safe_github_url(pr.get("html_url"), f"{api.HTML_BASE}/{full_name}/pull/{number}")
        return FetchedDoc(
            title=f"[{full_name} PR #{number}] {title_str}",
            text=_format_pr_text(full_name, pr, issue_comments, review_comments),
            url=url,
            external_id=_pr_external_id(full_name, number),
            modified_at=_parse_iso(pr.get("updated_at")),
            acl=source_acl,
        )

    @classmethod
    async def _get_branch_head(
        cls,
        http: httpx.AsyncClient,
        owner: str,
        repo: str,
        branch: str,
    ) -> tuple[str, str, datetime | None]:
        """Return ``(commit_sha, tree_sha, committed_at)`` for ``branch``."""
        payload = await api.get_branch(http, owner, repo, branch)
        commit = payload.get("commit")
        if not isinstance(commit, Mapping):
            raise ConnectorError("github branch missing commit metadata", code="github_api_error")
        commit_sha = commit.get("sha")
        if not isinstance(commit_sha, str) or not commit_sha:
            raise ConnectorError("github branch missing commit sha", code="github_api_error")
        inner = commit.get("commit")
        tree_sha = commit_sha
        committed_at: datetime | None = None
        if isinstance(inner, Mapping):
            tree_obj = inner.get("tree")
            if isinstance(tree_obj, Mapping) and isinstance(tree_obj.get("sha"), str):
                tree_sha = str(tree_obj["sha"])
            committer = inner.get("committer")
            if isinstance(committer, Mapping):
                committed_at = _parse_iso(committer.get("date"))
        return commit_sha, tree_sha, committed_at

    @classmethod
    async def _enumerate_repo_full(
        cls,
        http: httpx.AsyncClient,
        owner: str,
        repo: str,
        *,
        commit_sha: str,
        tree_sha: str,
        committed_at: datetime | None,
        cfg: _GitHubConfig,
        source_acl: SourceAcl,
        cap: int,
        budget: int | None = None,
    ) -> tuple[list[FetchedDoc], list[str], list[int], list[int], int, bool]:
        """Enumerate files, issues, and PRs for one repo.

        Returns ``(docs, file_paths, issue_nums, pr_nums, skipped, complete)``.
        When ``budget`` is provided (cascade re-examination), stops and returns
        ``complete=False`` if examined items exceed ``budget``.
        """
        docs: list[FetchedDoc] = []
        file_paths: list[str] = []
        issue_nums: list[int] = []
        pr_nums: list[int] = []
        skipped = 0
        examined = 0
        complete = True

        if cfg.include_code:
            entries, truncated = await api.get_git_tree(http, owner, repo, tree_sha)
            if truncated:
                complete = False
            file_count = 0
            for entry in entries:
                if entry.get("type") != "blob":
                    continue
                if file_count >= _MAX_FILES_PER_REPO:
                    skipped += 1
                    complete = False
                    continue
                if budget is not None and examined >= budget:
                    return docs, file_paths, issue_nums, pr_nums, skipped, False
                file_count += 1
                examined += 1
                doc = await cls._fetch_tree_file(
                    http,
                    owner,
                    repo,
                    commit_sha,
                    entry,
                    source_acl=source_acl,
                    cap=cap,
                    modified_at=committed_at,
                )
                if doc is None:
                    skipped += 1
                    continue
                docs.append(doc)
                path = entry.get("path")
                if isinstance(path, str):
                    file_paths.append(path)

        if cfg.include_issues:
            issues = await api.list_issues(http, owner, repo)
            for issue in issues:
                if budget is not None and examined >= budget:
                    return docs, file_paths, issue_nums, pr_nums, skipped, False
                examined += 1
                doc = await cls._fetch_issue_doc(http, owner, repo, issue, source_acl=source_acl)
                if doc is not None:
                    docs.append(doc)
                    num = issue.get("number")
                    if isinstance(num, int):
                        issue_nums.append(num)

        if cfg.include_prs:
            pulls = await api.list_pulls(http, owner, repo)
            for pr in pulls:
                if budget is not None and examined >= budget:
                    return docs, file_paths, issue_nums, pr_nums, skipped, False
                examined += 1
                doc = await cls._fetch_pr_doc(http, owner, repo, pr, source_acl=source_acl)
                if doc is not None:
                    docs.append(doc)
                    num = pr.get("number")
                    if isinstance(num, int):
                        pr_nums.append(num)

        return docs, file_paths, issue_nums, pr_nums, skipped, complete

    # --- full sync ------------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full enumeration of configured GitHub repos (ADR-0019 §3 bootstrap).

        Captures the baseline timestamp and per-repo commit SHAs **before**
        enumerating repository trees/issues/PRs so nothing changing mid-sync is
        missed on the first incremental replay.
        """
        from app.core.config import get_settings

        cap = get_settings().github_fetch_max_bytes
        cfg = _parse_config(source.config)
        cache = _EmailCache()

        # 1. Capture baseline timestamp BEFORE enumeration.
        baseline_since = _utc_now_iso()

        # 2. Resolve target repositories.
        targets = await cls._resolve_target_repos(run.http, cfg)

        docs: list[FetchedDoc] = []
        repo_cursors: dict[str, dict[str, Any]] = {}
        skipped = 0

        for owner, repo_name, repo_meta in targets:
            full_name = f"{owner}/{repo_name}"
            if repo_meta is None:
                skipped += 1
                continue
            branch = cfg.branch or str(repo_meta.get("default_branch") or "main")
            # Capture branch head SHA BEFORE enumerating this repo's contents.
            commit_sha, tree_sha, committed_at = await cls._get_branch_head(
                run.http, owner, repo_name, branch
            )
            try:
                acl_snapshot = await cls._fetch_repo_acl(
                    run.http,
                    owner,
                    repo_name,
                    repo_meta,
                    direct_only=cfg.direct_only,
                    ctx=run.acl_context,
                    cache=cache,
                )
            except _AclUnavailable:
                # Unknown rights ⇒ never ingest this repo (fail closed).
                skipped += 1
                continue

            (
                repo_docs,
                file_paths,
                issue_nums,
                pr_nums,
                repo_skipped,
                _,
            ) = await cls._enumerate_repo_full(
                run.http,
                owner,
                repo_name,
                commit_sha=commit_sha,
                tree_sha=tree_sha,
                committed_at=committed_at,
                cfg=cfg,
                source_acl=acl_snapshot.source_acl,
                cap=cap,
            )
            docs.extend(repo_docs)
            skipped += repo_skipped
            repo_cursors[full_name] = {
                "branch": branch,
                "sha": commit_sha,
                "acl_hash": acl_snapshot.acl_hash,
                "files": sorted(set(file_paths)),
                "issues": sorted(set(issue_nums)),
                "prs": sorted(set(pr_nums)),
            }

        baseline_cursor = _encode_cursor(since=baseline_since, repos=repo_cursors)
        return FullSyncResult(
            docs=tuple(docs),
            baseline_cursor=baseline_cursor,
            skipped_count=skipped,
        )

    # --- incremental sync -----------------------------------------------------

    @classmethod
    async def fetch_changes(
        cls, source: Source, cursor: str, run: ConnectorRun
    ) -> AsyncIterator[SyncPage]:
        """Incremental replay over per-repo commit SHAs and ``since`` timestamp.

        Yields one :class:`SyncPage` per processed repository (or a single
        terminal page when no repositories are active). Emits:

        * ``deleted_external_ids`` for removed/renamed/un-ingestible files and
          deleted/revoked repositories;
        * ``stale_scope_ids`` when a repository's ACL changes (or repo is
          deleted/inaccessible), paired with budget-bounded in-run
          re-examination of that repo's corpus;
        * ``integrity=PageIntegrity.INCOMPLETE`` whenever ACL rights or a
          cascade's affected set cannot be proven complete (ACL fetch failure,
          cascade enumeration failure, truncated tree, or budget exhaustion).
        """
        from app.core.config import get_settings

        cap = get_settings().github_fetch_max_bytes
        cfg = _parse_config(source.config)
        prev_since, prev_repos = _decode_cursor(cursor)
        new_since = _utc_now_iso()
        cache = _EmailCache()
        refetch_budget = _CASCADE_REFETCH_BUDGET

        targets = await cls._resolve_target_repos(run.http, cfg)
        active_names = {f"{o}/{r}" for o, r, meta in targets if meta is not None}

        # Reconcile repositories removed from config or deleted/revoked (404).
        removed_deleted: set[str] = set()
        removed_stale: set[str] = set()
        running_cursors: dict[str, dict[str, Any]] = dict(prev_repos)

        for prev_name, old_state in list(prev_repos.items()):
            if prev_name not in active_names:
                removed_deleted |= _tracked_ids_from_state(prev_name, old_state)
                removed_stale.add(_repo_scope_id(prev_name))
                running_cursors.pop(prev_name, None)

        active_targets = [(o, r, m) for o, r, m in targets if m is not None]
        if not active_targets:
            yield SyncPage(
                upserts=(),
                deleted_external_ids=frozenset(removed_deleted),
                next_cursor=_encode_cursor(since=new_since, repos=running_cursors),
                stale_scope_ids=frozenset(removed_stale),
                integrity=PageIntegrity.COMPLETE,
            )
            return

        for index, (owner, repo_name, repo_meta) in enumerate(active_targets):
            full_name = f"{owner}/{repo_name}"
            repo_scope = _repo_scope_id(full_name)
            prev_state = prev_repos.get(full_name)
            branch = cfg.branch or str(repo_meta.get("default_branch") or "main")

            upserts: list[FetchedDoc] = []
            deleted: set[str] = set()
            stale_scopes: set[str] = set()
            incomplete = False

            if index == 0:
                deleted |= removed_deleted
                stale_scopes |= removed_stale

            commit_sha, tree_sha, committed_at = await cls._get_branch_head(
                run.http, owner, repo_name, branch
            )

            try:
                acl_snapshot = await cls._fetch_repo_acl(
                    run.http,
                    owner,
                    repo_name,
                    repo_meta,
                    direct_only=cfg.direct_only,
                    ctx=run.acl_context,
                    cache=cache,
                )
            except _AclUnavailable:
                stale_scopes.add(repo_scope)
                incomplete = True
                yield SyncPage(
                    upserts=(),
                    deleted_external_ids=frozenset(deleted),
                    next_cursor=_encode_cursor(since=new_since, repos=running_cursors),
                    stale_scope_ids=frozenset(stale_scopes),
                    integrity=PageIntegrity.INCOMPLETE,
                )
                continue

            prev_sha = prev_state.get("sha") if isinstance(prev_state, Mapping) else None
            prev_acl_hash = prev_state.get("acl_hash") if isinstance(prev_state, Mapping) else None
            prev_files = (
                {f for f in prev_state.get("files", []) if isinstance(f, str)}
                if isinstance(prev_state, Mapping)
                else set()
            )
            prev_issues = (
                {n for n in prev_state.get("issues", []) if isinstance(n, int)}
                if isinstance(prev_state, Mapping)
                else set()
            )
            prev_prs = (
                {n for n in prev_state.get("prs", []) if isinstance(n, int)}
                if isinstance(prev_state, Mapping)
                else set()
            )

            acl_changed = prev_state is not None and prev_acl_hash != acl_snapshot.acl_hash
            is_new_repo = prev_state is None

            if acl_changed or is_new_repo:
                if acl_changed:
                    # Active container-cascade invalidation (ADR-0019 §3):
                    # stale-stamp every known descendant immediately, then
                    # re-examine within budget.
                    stale_scopes.add(repo_scope)
                try:
                    (
                        repo_docs,
                        new_files,
                        new_issues,
                        new_prs,
                        _,
                        enum_complete,
                    ) = await cls._enumerate_repo_full(
                        run.http,
                        owner,
                        repo_name,
                        commit_sha=commit_sha,
                        tree_sha=tree_sha,
                        committed_at=committed_at,
                        cfg=cfg,
                        source_acl=acl_snapshot.source_acl,
                        cap=cap,
                        budget=refetch_budget if acl_changed else None,
                    )
                except ConnectorError:
                    if acl_changed:
                        # Cascade enumeration failure ⇒ unprovable affected set.
                        incomplete = True
                    else:
                        raise
                else:
                    if acl_changed:
                        refetch_budget = max(0, refetch_budget - len(repo_docs))
                    upserts.extend(repo_docs)
                    if not enum_complete:
                        incomplete = True
                    if enum_complete:
                        for gone in prev_files - set(new_files):
                            deleted.add(_file_external_id(full_name, gone))
                        prev_files = set(new_files)
                        prev_issues = set(new_issues)
                        prev_prs = set(new_prs)
            else:
                # Incremental path: ACL unchanged — diff commits + updated issues/PRs.
                if cfg.include_code and isinstance(prev_sha, str) and prev_sha != commit_sha:
                    comparison = await api.compare_commits(
                        run.http, owner, repo_name, prev_sha, commit_sha
                    )
                    changed_files = comparison.get("files")
                    if not isinstance(changed_files, list):
                        incomplete = True
                    else:
                        tree_entries, truncated = await api.get_git_tree(
                            run.http, owner, repo_name, tree_sha
                        )
                        if truncated:
                            incomplete = True
                        tree_by_path: dict[str, dict[str, Any]] = {
                            str(e["path"]): e
                            for e in tree_entries
                            if isinstance(e.get("path"), str)
                        }
                        for change in changed_files:
                            if not isinstance(change, Mapping):
                                continue
                            status = str(change.get("status") or "")
                            filename = change.get("filename")
                            prev_filename = change.get("previous_filename")
                            if status == "removed" and isinstance(filename, str):
                                deleted.add(_file_external_id(full_name, filename))
                                prev_files.discard(filename)
                                continue
                            if status == "renamed" and isinstance(prev_filename, str):
                                deleted.add(_file_external_id(full_name, prev_filename))
                                prev_files.discard(prev_filename)
                            if not isinstance(filename, str):
                                continue
                            tree_entry = tree_by_path.get(filename)
                            if tree_entry is None:
                                deleted.add(_file_external_id(full_name, filename))
                                prev_files.discard(filename)
                                continue
                            doc = await cls._fetch_tree_file(
                                run.http,
                                owner,
                                repo_name,
                                commit_sha,
                                tree_entry,
                                source_acl=acl_snapshot.source_acl,
                                cap=cap,
                                modified_at=committed_at,
                            )
                            if doc is None:
                                # File became binary, oversized, or symlink: remove.
                                deleted.add(_file_external_id(full_name, filename))
                                prev_files.discard(filename)
                                continue
                            upserts.append(doc)
                            prev_files.add(filename)

                if cfg.include_issues:
                    issues = await api.list_issues(run.http, owner, repo_name, since=prev_since)
                    for issue in issues:
                        doc = await cls._fetch_issue_doc(
                            run.http,
                            owner,
                            repo_name,
                            issue,
                            source_acl=acl_snapshot.source_acl,
                        )
                        if doc is not None:
                            upserts.append(doc)
                            num = issue.get("number")
                            if isinstance(num, int):
                                prev_issues.add(num)

                if cfg.include_prs:
                    pulls = await api.list_pulls(run.http, owner, repo_name, since=prev_since)
                    for pr in pulls:
                        doc = await cls._fetch_pr_doc(
                            run.http,
                            owner,
                            repo_name,
                            pr,
                            source_acl=acl_snapshot.source_acl,
                        )
                        if doc is not None:
                            upserts.append(doc)
                            num = pr.get("number")
                            if isinstance(num, int):
                                prev_prs.add(num)

            if not incomplete:
                running_cursors[full_name] = {
                    "branch": branch,
                    "sha": commit_sha,
                    "acl_hash": acl_snapshot.acl_hash,
                    "files": sorted(prev_files),
                    "issues": sorted(prev_issues),
                    "prs": sorted(prev_prs),
                }

            yield SyncPage(
                upserts=tuple(upserts),
                deleted_external_ids=frozenset(deleted),
                next_cursor=_encode_cursor(since=new_since, repos=running_cursors),
                stale_scope_ids=frozenset(stale_scopes),
                integrity=(PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE),
            )


__all__ = ("GitHubConnector",)
