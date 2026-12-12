"""Bitbucket Cloud connector — read-only sync, ACL mirroring & incremental cursor.

Implements Issue #1160 following ADR-0004 (plain httpx, domain types only) and
ADR-0019 (managed OAuth, ``acl_enforced`` mirroring, page-shaped incremental
sync with active container-cascade invalidation).

Capabilities (auto-discovered off :class:`BitbucketConnector`):

* ``oauth_spec()`` — Bitbucket Cloud OAuth 2.0 endpoints + fixed pinned host
  allowlist (``bitbucket.org``, ``api.bitbucket.org``);
* ``fetch_account_email(http)`` — post-exchange identity probe (``/2.0/user`` +
  confirmed ``/2.0/user/emails``);
* ``sync(source, run)`` — full enumeration of selected workspaces/repositories
  (READMEs/docs/text files, pull requests, and issues with comments and
  Bitbucket deep links), capturing the baseline cursor **before** enumeration;
* ``fetch_changes(source, cursor, run)`` — incremental replay using per-repo
  commit hash diffstats + ISO ``updated_on`` timestamp cursor, with repo-level
  ACL cascade invalidation (``stale_scope_ids`` + budget-bounded re-examination
  + ``integrity=INCOMPLETE`` fail-closed escape hatch);
* ``map_acl(raw, ctx)`` — pure, fail-closed repository user & group permission
  mapper (:mod:`app.connectors.bitbucket.acl`).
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
from app.connectors.bitbucket import api
from app.connectors.bitbucket.acl import CONTENT_READ_ROLES
from app.connectors.bitbucket.acl import map_acl as _map_acl_impl
from app.connectors.oauth import OAuthSpec
from app.core.logging import get_logger
from app.domain.entities import Source

_CURSOR_PREFIX = "bb-v1:"
_CURSOR_VERSION = 1

_WORKSPACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,61}$")
_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9_./-]{1,255}$")

_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "workspace",
        "repos",
        "branch",
        "include_code",
        "include_prs",
        "include_issues",
        "direct_only",
    }
)

# Bitbucket commit_file attributes indicating symlinks or subrepositories.
_NON_REGULAR_ATTRIBUTES = frozenset({"link", "subrepository"})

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
class _BitbucketConfig:
    workspace: str | None
    repos: tuple[str, ...]
    branch: str | None
    include_code: bool
    include_prs: bool
    include_issues: bool
    direct_only: bool


@dataclass(slots=True)
class _EmailCache:
    """Call-local memo of Bitbucket account_id -> resolved email (never module-scoped)."""

    by_account: dict[str, str | None] = field(default_factory=dict)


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
            "each entry in repos must be a 'workspace/repo_slug' string",
            code="invalid_config",
        )
    slug = raw.strip()
    if "/" not in slug or slug.count("/") != 1:
        raise ConnectorConfigError(
            f"invalid repository slug {raw!r}; expected 'workspace/repo_slug'",
            code="invalid_config",
        )
    workspace, repo = slug.split("/", 1)
    if (
        not _WORKSPACE_RE.match(workspace)
        or not _REPO_SEGMENT_RE.match(repo)
        or repo in {".", ".."}
        or ".." in repo
    ):
        raise ConnectorConfigError(
            f"invalid repository slug {raw!r}; expected 'workspace/repo_slug'",
            code="invalid_config",
        )
    return f"{workspace}/{repo}"


def _parse_config(config: Mapping[str, object]) -> _BitbucketConfig:
    unknown = sorted(k for k in config if k not in _ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ConnectorConfigError(
            f"unknown bitbucket config field(s): {', '.join(unknown)}",
            code="invalid_config",
        )

    raw_workspace = config.get("workspace")
    workspace: str | None = None
    if raw_workspace is not None:
        if not isinstance(raw_workspace, str) or not _WORKSPACE_RE.match(raw_workspace.strip()):
            raise ConnectorConfigError(
                "bitbucket workspace must be a valid workspace slug",
                code="invalid_config",
            )
        workspace = raw_workspace.strip()

    raw_repos = config.get("repos")
    repos: list[str] = []
    if raw_repos is not None:
        if not isinstance(raw_repos, list):
            raise ConnectorConfigError(
                "bitbucket repos must be a list of 'workspace/repo_slug' strings",
                code="invalid_config",
            )
        seen_lower: set[str] = set()
        for item in raw_repos:
            slug = _validate_repo_slug(item)
            folded = slug.casefold()
            if folded not in seen_lower:
                seen_lower.add(folded)
                repos.append(slug)

    if workspace is None and not repos:
        raise ConnectorConfigError(
            "bitbucket config requires 'workspace' or a non-empty 'repos' list",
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
                "bitbucket branch must be a valid branch name",
                code="invalid_config",
            )
        branch = raw_branch.strip()

    bool_values: dict[str, bool] = {}
    for key, default in (
        ("include_code", True),
        ("include_prs", True),
        ("include_issues", True),
        ("direct_only", False),
    ):
        val = config.get(key, default)
        if not isinstance(val, bool):
            raise ConnectorConfigError(
                f"bitbucket {key} must be a boolean",
                code="invalid_config",
            )
        bool_values[key] = val

    if not (
        bool_values["include_code"] or bool_values["include_prs"] or bool_values["include_issues"]
    ):
        raise ConnectorConfigError(
            "at least one of include_code, include_prs, or include_issues must be true",
            code="invalid_config",
        )

    return _BitbucketConfig(
        workspace=workspace,
        repos=tuple(sorted(repos, key=str.casefold)),
        branch=branch,
        include_code=bool_values["include_code"],
        include_prs=bool_values["include_prs"],
        include_issues=bool_values["include_issues"],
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
    control_count = sum(
        1 for ch in text if ord(ch) < 32 and ch not in {"\t", "\n", "\r", "\f", "\b"}
    )
    if len(text) > 0 and (control_count / len(text)) > _MAX_CONTROL_RATIO:
        return None
    return text


def _safe_bitbucket_url(candidate: object, fallback: str) -> str:
    if isinstance(candidate, str) and candidate.startswith("https://bitbucket.org/"):
        return candidate
    return fallback


def _extract_html_link(obj: Mapping[str, Any]) -> str | None:
    links = obj.get("links")
    if isinstance(links, Mapping):
        html = links.get("html")
        if isinstance(html, Mapping):
            href = html.get("href")
            if isinstance(href, str) and href:
                return href
    return None


def _file_external_id(full_name: str, path: str) -> str:
    return f"bitbucket:file:{full_name}:{path}"


def _pr_external_id(full_name: str, pr_id: int) -> str:
    return f"bitbucket:pr:{full_name}#{pr_id}"


def _issue_external_id(full_name: str, issue_id: int) -> str:
    return f"bitbucket:issue:{full_name}#{issue_id}"


def _repo_scope_id(full_name: str) -> str:
    return f"repo:{full_name}"


def _file_deep_link(full_name: str, commit_hash: str, path: str, text: str) -> str:
    line_count = len(text.splitlines())
    base = f"{api.HTML_BASE}/{full_name}/src/{commit_hash}/{path}"
    if line_count > 0:
        return f"{base}#lines-1:{line_count}"
    return base


def _effective_permission_role(entry: Mapping[str, Any]) -> str | None:
    perm = entry.get("permission")
    if isinstance(perm, str):
        folded = perm.casefold()
        if folded in CONTENT_READ_ROLES:
            return folded
    role = entry.get("role")
    if isinstance(role, str):
        folded = role.casefold()
        if folded in CONTENT_READ_ROLES:
            return folded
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
        raise CursorExpiredError("bitbucket cursor missing version prefix")
    try:
        data = json.loads(cursor[len(_CURSOR_PREFIX) :])
    except ValueError as exc:
        raise CursorExpiredError("bitbucket cursor is malformed JSON") from exc
    if not isinstance(data, dict) or data.get("v") != _CURSOR_VERSION:
        raise CursorExpiredError("bitbucket cursor version unsupported")
    since = data.get("since")
    if not isinstance(since, str) or _parse_iso(since) is None:
        raise CursorExpiredError("bitbucket cursor missing valid timestamp")
    raw_repos = data.get("repos")
    if not isinstance(raw_repos, dict):
        raise CursorExpiredError("bitbucket cursor missing repos map")
    repos: dict[str, dict[str, Any]] = {}
    for name, state in raw_repos.items():
        if not isinstance(name, str) or not isinstance(state, dict):
            raise CursorExpiredError("bitbucket cursor repo state malformed")
        repos[name] = dict(state)
    return since, repos


def _user_display_name(user_obj: object) -> str:
    if isinstance(user_obj, Mapping):
        for key in ("nickname", "username", "display_name", "account_id"):
            val = user_obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return "unknown"


def _content_raw(obj: Mapping[str, Any], field_name: str = "content") -> str:
    val = obj.get(field_name)
    if isinstance(val, Mapping):
        raw = val.get("raw")
        if isinstance(raw, str):
            return raw.strip()
    if isinstance(val, str):
        return val.strip()
    return ""


def _format_pr_text(
    full_name: str,
    pr: Mapping[str, Any],
    comments: list[dict[str, Any]],
) -> str:
    pr_id = pr.get("id", "")
    title = str(pr.get("title") or "")
    state = str(pr.get("state") or "OPEN")
    author = _user_display_name(pr.get("author"))
    source_branch = ""
    dest_branch = ""
    src_obj = pr.get("source")
    if isinstance(src_obj, Mapping):
        br = src_obj.get("branch")
        if isinstance(br, Mapping) and isinstance(br.get("name"), str):
            source_branch = br["name"]
    dst_obj = pr.get("destination")
    if isinstance(dst_obj, Mapping):
        br = dst_obj.get("branch")
        if isinstance(br, Mapping) and isinstance(br.get("name"), str):
            dest_branch = br["name"]
    description = str(pr.get("description") or "").strip() or _content_raw(pr, "summary")

    lines = [
        f"# Pull Request #{pr_id}: {title}",
        f"Repository: {full_name}",
        f"State: {state}",
        f"Author: {author}",
    ]
    if source_branch and dest_branch:
        lines.append(f"Branches: {source_branch} -> {dest_branch}")
    if description:
        lines.extend(["", description])

    if comments:
        lines.extend(["", "## Comments"])
        for comment in comments:
            if comment.get("deleted") is True:
                continue
            c_author = _user_display_name(comment.get("user"))
            c_body = _content_raw(comment, "content")
            if not c_body:
                continue
            c_url = _extract_html_link(comment) or ""
            inline = comment.get("inline")
            loc = ""
            if isinstance(inline, Mapping):
                path = str(inline.get("path") or "")
                line_num = inline.get("to") or inline.get("from")
                loc = f"{path}:{line_num}" if path and line_num else path
            header = f"### {c_author}"
            if loc:
                header += f" on `{loc}`"
            if c_url:
                header += f" — {c_url}"
            lines.extend(["", header, c_body])
    return "\n".join(lines).strip()


def _format_issue_text(
    full_name: str,
    issue: Mapping[str, Any],
    comments: list[dict[str, Any]],
) -> str:
    issue_id = issue.get("id", "")
    title = str(issue.get("title") or "")
    state = str(issue.get("state") or "new")
    kind = str(issue.get("kind") or "")
    priority = str(issue.get("priority") or "")
    reporter = _user_display_name(issue.get("reporter"))
    body = _content_raw(issue, "content")

    lines = [
        f"# Issue #{issue_id}: {title}",
        f"Repository: {full_name}",
        f"State: {state}",
        f"Reporter: {reporter}",
    ]
    if kind:
        lines.append(f"Kind: {kind}")
    if priority:
        lines.append(f"Priority: {priority}")
    if body:
        lines.extend(["", body])

    if comments:
        lines.extend(["", "## Comments"])
        for comment in comments:
            if comment.get("deleted") is True:
                continue
            c_author = _user_display_name(comment.get("user"))
            c_body = _content_raw(comment, "content")
            if not c_body:
                continue
            c_time = str(comment.get("created_on") or "")
            c_url = _extract_html_link(comment) or ""
            header = f"### {c_author}"
            if c_time:
                header += f" ({c_time})"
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
    prs = state.get("prs")
    if isinstance(prs, list):
        for num in prs:
            if isinstance(num, int):
                deleted.add(_pr_external_id(full_name, num))
    issues = state.get("issues")
    if isinstance(issues, list):
        for num in issues:
            if isinstance(num, int):
                deleted.add(_issue_external_id(full_name, num))
    return deleted


def _default_branch_name(repo_meta: Mapping[str, Any]) -> str:
    mainbranch = repo_meta.get("mainbranch")
    if isinstance(mainbranch, Mapping):
        name = mainbranch.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return "main"


def _diffstat_path(side: object) -> str | None:
    if isinstance(side, Mapping):
        path = side.get("path")
        if isinstance(path, str) and path:
            return path
    return None


@dataclass(frozen=True, eq=False, repr=False)
class BitbucketConnector:
    """Managed read-only Bitbucket Cloud connector (issue #1160, ADR-0019)."""

    name = "bitbucket"

    # --- config + OAuth capability ------------------------------------------

    @classmethod
    def validate_config(cls, config: dict[str, object]) -> dict[str, object]:
        """Validate + normalize Bitbucket source config into portable JSON (INV-8)."""
        cfg = _parse_config(config)
        normalized: dict[str, object] = {
            "include_code": cfg.include_code,
            "include_prs": cfg.include_prs,
            "include_issues": cfg.include_issues,
            "direct_only": cfg.direct_only,
        }
        if cfg.workspace is not None:
            normalized["workspace"] = cfg.workspace
        if cfg.repos:
            normalized["repos"] = list(cfg.repos)
        if cfg.branch is not None:
            normalized["branch"] = cfg.branch
        return normalized

    @classmethod
    def oauth_spec(cls) -> OAuthSpec:
        """Bitbucket Cloud OAuth 2.0 endpoints + fixed pinned host set (ADR-0019)."""
        from app.core.config import get_settings

        return OAuthSpec(
            authorize_url="https://bitbucket.org/site/oauth2/authorize",
            token_url="https://bitbucket.org/site/oauth2/access_token",
            scopes=("account", "email", "repository", "pullrequest", "issue"),
            client_id=get_settings().bitbucket_oauth_client_id,
            client_secret=get_settings().bitbucket_oauth_client_secret,
            allowed_hosts=(
                "bitbucket.org",
                "api.bitbucket.org",
            ),
        )

    @classmethod
    async def fetch_account_email(cls, http: httpx.AsyncClient) -> str | None:
        """Post-exchange identity probe (``/2.0/user`` + confirmed ``/2.0/user/emails``)."""
        return await api.fetch_viewer_email(http)

    # --- ACL capability (pure) ----------------------------------------------

    @classmethod
    def map_acl(cls, raw: Mapping[str, object], ctx: AclMappingContext) -> frozenset[str]:
        """Pure, fail-closed Bitbucket repository permission mapper (see ``acl.py``)."""
        return _map_acl_impl(raw, ctx)

    # --- health --------------------------------------------------------------

    @classmethod
    async def health(cls, source: Source, run: ConnectorRun) -> ConnectorHealth:
        """Bounded token-validity probe against ``/2.0/user`` (never raises)."""
        try:
            email = await api.fetch_viewer_email(run.http)
        except Exception as exc:  # noqa: BLE001 — probe faults return unhealthy
            return ConnectorHealth(healthy=False, detail=type(exc).__name__)
        return ConnectorHealth(healthy=True, detail=email)

    # --- internal helpers ----------------------------------------------------

    @classmethod
    async def _resolve_target_repos(
        cls, http: httpx.AsyncClient, cfg: _BitbucketConfig
    ) -> list[tuple[str, str, dict[str, Any] | None]]:
        """Resolve ``(workspace, repo_slug, meta_or_none)`` tuples for configured scope."""
        by_key: dict[str, tuple[str, str, dict[str, Any] | None]] = {}
        if cfg.workspace is not None:
            ws_repos = await api.list_workspace_repos(http, cfg.workspace)
            for entry in ws_repos:
                full = entry.get("full_name")
                if isinstance(full, str) and "/" in full:
                    ws, slug = full.split("/", 1)
                else:
                    raw_slug = entry.get("slug")
                    if not isinstance(raw_slug, str) or not raw_slug:
                        continue
                    ws, slug = cfg.workspace, raw_slug
                    full = f"{ws}/{slug}"
                by_key[full.casefold()] = (ws, slug, entry)
        for repo_full in cfg.repos:
            folded = repo_full.casefold()
            if folded in by_key:
                continue
            ws, slug = repo_full.split("/", 1)
            meta = await api.get_repo(http, ws, slug)
            by_key[folded] = (ws, slug, meta)
        return [by_key[k] for k in sorted(by_key)]

    @classmethod
    async def _resolve_user_email(
        cls,
        http: httpx.AsyncClient,
        user_obj: Mapping[str, Any],
        *,
        cache: _EmailCache,
    ) -> str | None:
        inline = user_obj.get("email")
        if isinstance(inline, str) and inline.strip():
            return inline.strip()
        account_id = user_obj.get("account_id") or user_obj.get("uuid")
        if not isinstance(account_id, str) or not account_id.strip():
            return None
        key = account_id.strip().casefold()
        if key in cache.by_account:
            return cache.by_account[key]
        try:
            profile = await api.get_user(http, account_id.strip())
        except ConnectorError:
            cache.by_account[key] = None
            return None
        email = profile.get("email") if isinstance(profile, Mapping) else None
        resolved = email.strip() if isinstance(email, str) and email.strip() else None
        cache.by_account[key] = resolved
        return resolved

    @classmethod
    async def _fetch_repo_acl(
        cls,
        http: httpx.AsyncClient,
        workspace: str,
        repo_slug: str,
        repo_meta: Mapping[str, Any],
        *,
        direct_only: bool,
        ctx: AclMappingContext | None,
        cache: _EmailCache,
    ) -> _RepoAclSnapshot:
        """Build the repository's mirrored ACL snapshot (fail closed on error)."""
        full_name = f"{workspace}/{repo_slug}"
        scope_ids: set[str] = {_repo_scope_id(full_name), f"workspace:{workspace}"}
        project = repo_meta.get("project")
        if isinstance(project, Mapping):
            proj_key = project.get("key")
            if isinstance(proj_key, str) and proj_key:
                scope_ids.add(f"project:{workspace}/{proj_key}")

        # Bitbucket exposes repo privacy via `is_private`. Only explicit False is public.
        is_public = repo_meta.get("is_private") is False
        if is_public:
            raw_acl: dict[str, object] = {
                "is_private": False,
                "direct_only": direct_only,
                "permissions": [{"type": "anyone", "role": "read"}],
            }
            principals = cls.map_acl(raw_acl, _fallback_ctx(ctx))
            return _RepoAclSnapshot(
                raw=raw_acl,
                acl_hash=_hash_acl(raw_acl),
                source_acl=SourceAcl(principals=principals, scope_ids=frozenset(scope_ids)),
            )

        # Private or unknown privacy: MUST fetch explicit repository user permissions.
        user_perms: list[dict[str, Any]] | None = None
        for attempt in range(_ACL_FETCH_ATTEMPTS):
            try:
                user_perms = await api.list_repo_user_permissions(http, workspace, repo_slug)
                break
            except ConnectorError as exc:
                if attempt == _ACL_FETCH_ATTEMPTS - 1:
                    get_logger(__name__).warning(
                        "bitbucket.acl_fetch_failed",
                        repo=full_name,
                        code=exc.code,
                    )
                    raise _AclUnavailable(full_name) from exc
        if user_perms is None:
            raise _AclUnavailable(full_name)

        entries: list[dict[str, object]] = []
        for entry in user_perms:
            role = _effective_permission_role(entry)
            if role is None:
                continue
            user_obj = entry.get("user")
            if not isinstance(user_obj, Mapping):
                continue
            email = await cls._resolve_user_email(http, user_obj, cache=cache)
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

        # Fetch repository group permissions (empty on 404; error fails closed).
        try:
            group_perms = await api.list_repo_group_permissions(http, workspace, repo_slug)
        except ConnectorError as exc:
            get_logger(__name__).warning(
                "bitbucket.group_acl_fetch_failed",
                repo=full_name,
                code=exc.code,
            )
            raise _AclUnavailable(full_name) from exc

        for gp in group_perms:
            group_role = _effective_permission_role(gp)
            group_obj = gp.get("group")
            if group_role is None or not isinstance(group_obj, Mapping):
                continue
            group_slug = group_obj.get("slug")
            if not isinstance(group_slug, str) or not group_slug:
                continue
            entries.append(
                {
                    "type": "group",
                    "role": group_role,
                    "slug": group_slug,
                    "workspace": workspace,
                }
            )
            if direct_only:
                continue
            try:
                members = await api.list_group_members(http, workspace, group_slug)
            except ConnectorError as exc:
                # Fail closed for this group: keep unexpanded group entry (grants nobody).
                get_logger(__name__).info(
                    "bitbucket.group_members_unavailable",
                    repo=full_name,
                    group=group_slug,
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
                        "role": group_role,
                        "email": member_email,
                        "inherited": True,
                        "group": group_slug,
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
            "is_private": True,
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
        workspace: str,
        repo_slug: str,
        commit_hash: str,
        entry: Mapping[str, Any],
        *,
        source_acl: SourceAcl,
        cap: int,
        modified_at: datetime | None,
    ) -> FetchedDoc | None:
        """Fetch and validate one Bitbucket ``commit_file`` entry, or ``None`` if skipped."""
        full_name = f"{workspace}/{repo_slug}"
        if entry.get("type") != "commit_file":
            return None
        raw_attrs = entry.get("attributes")
        if isinstance(raw_attrs, list) and any(
            isinstance(a, str) and a in _NON_REGULAR_ATTRIBUTES for a in raw_attrs
        ):
            get_logger(__name__).info(
                "bitbucket.skip_non_regular_file",
                repo=full_name,
                path=entry.get("path"),
                attributes=raw_attrs,
            )
            return None
        path = entry.get("path")
        if not isinstance(path, str) or not _is_eligible_text_path(path):
            return None
        declared_size = entry.get("size")
        if isinstance(declared_size, int) and declared_size > cap:
            get_logger(__name__).info(
                "bitbucket.skip_oversize",
                repo=full_name,
                path=path,
                size=declared_size,
            )
            return None
        payload = await api.get_file_content(
            http, workspace, repo_slug, commit_hash, path, max_bytes=cap
        )
        if payload is None:
            get_logger(__name__).info(
                "bitbucket.skip_oversize_or_missing", repo=full_name, path=path
            )
            return None
        text = _decode_text_if_not_binary(payload)
        if text is None:
            get_logger(__name__).info("bitbucket.skip_binary", repo=full_name, path=path)
            return None
        return FetchedDoc(
            title=f"{full_name}/{path}",
            text=text,
            url=_file_deep_link(full_name, commit_hash, path, text),
            external_id=_file_external_id(full_name, path),
            modified_at=modified_at,
            acl=source_acl,
        )

    @classmethod
    async def _fetch_pr_doc(
        cls,
        http: httpx.AsyncClient,
        workspace: str,
        repo_slug: str,
        pr: Mapping[str, Any],
        *,
        source_acl: SourceAcl,
    ) -> FetchedDoc | None:
        pr_id = pr.get("id")
        if not isinstance(pr_id, int):
            return None
        full_name = f"{workspace}/{repo_slug}"
        comments = await api.list_pr_comments(http, workspace, repo_slug, pr_id)
        title_str = str(pr.get("title") or f"PR #{pr_id}")
        url = _safe_bitbucket_url(
            _extract_html_link(pr),
            f"{api.HTML_BASE}/{full_name}/pull-requests/{pr_id}",
        )
        return FetchedDoc(
            title=f"[{full_name} PR #{pr_id}] {title_str}",
            text=_format_pr_text(full_name, pr, comments),
            url=url,
            external_id=_pr_external_id(full_name, pr_id),
            modified_at=_parse_iso(pr.get("updated_on")),
            acl=source_acl,
        )

    @classmethod
    async def _fetch_issue_doc(
        cls,
        http: httpx.AsyncClient,
        workspace: str,
        repo_slug: str,
        issue: Mapping[str, Any],
        *,
        source_acl: SourceAcl,
    ) -> FetchedDoc | None:
        issue_id = issue.get("id")
        if not isinstance(issue_id, int):
            return None
        full_name = f"{workspace}/{repo_slug}"
        comments = await api.list_issue_comments(http, workspace, repo_slug, issue_id)
        title_str = str(issue.get("title") or f"Issue #{issue_id}")
        url = _safe_bitbucket_url(
            _extract_html_link(issue),
            f"{api.HTML_BASE}/{full_name}/issues/{issue_id}",
        )
        return FetchedDoc(
            title=f"[{full_name}#{issue_id}] {title_str}",
            text=_format_issue_text(full_name, issue, comments),
            url=url,
            external_id=_issue_external_id(full_name, issue_id),
            modified_at=_parse_iso(issue.get("updated_on")),
            acl=source_acl,
        )

    @classmethod
    async def _get_branch_head(
        cls,
        http: httpx.AsyncClient,
        workspace: str,
        repo_slug: str,
        branch: str,
    ) -> tuple[str, datetime | None]:
        """Return ``(commit_hash, committed_at)`` for ``branch``."""
        payload = await api.get_branch(http, workspace, repo_slug, branch)
        target = payload.get("target")
        if not isinstance(target, Mapping):
            raise ConnectorError(
                "bitbucket branch missing target metadata", code="bitbucket_api_error"
            )
        commit_hash = target.get("hash")
        if not isinstance(commit_hash, str) or not commit_hash:
            raise ConnectorError("bitbucket branch missing commit hash", code="bitbucket_api_error")
        committed_at = _parse_iso(target.get("date"))
        return commit_hash, committed_at

    @classmethod
    async def _enumerate_repo_full(
        cls,
        http: httpx.AsyncClient,
        workspace: str,
        repo_slug: str,
        *,
        commit_hash: str,
        committed_at: datetime | None,
        cfg: _BitbucketConfig,
        source_acl: SourceAcl,
        cap: int,
        budget: int | None = None,
    ) -> tuple[list[FetchedDoc], list[str], list[int], list[int], int, bool]:
        """Enumerate files, pull requests, and issues for one repo.

        Returns ``(docs, file_paths, pr_ids, issue_ids, skipped, complete)``.
        When ``budget`` is provided (cascade re-examination), stops and returns
        ``complete=False`` if examined items exceed ``budget``.
        """
        docs: list[FetchedDoc] = []
        file_paths: list[str] = []
        pr_ids: list[int] = []
        issue_ids: list[int] = []
        skipped = 0
        examined = 0
        complete = True

        if cfg.include_code:
            entries, truncated = await api.list_repo_tree(http, workspace, repo_slug, commit_hash)
            if truncated:
                complete = False
            file_count = 0
            for entry in entries:
                if entry.get("type") != "commit_file":
                    continue
                if file_count >= _MAX_FILES_PER_REPO:
                    skipped += 1
                    complete = False
                    continue
                if budget is not None and examined >= budget:
                    return docs, file_paths, pr_ids, issue_ids, skipped, False
                file_count += 1
                examined += 1
                doc = await cls._fetch_tree_file(
                    http,
                    workspace,
                    repo_slug,
                    commit_hash,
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

        if cfg.include_prs:
            pulls = await api.list_pull_requests(http, workspace, repo_slug)
            for pr in pulls:
                if budget is not None and examined >= budget:
                    return docs, file_paths, pr_ids, issue_ids, skipped, False
                examined += 1
                doc = await cls._fetch_pr_doc(http, workspace, repo_slug, pr, source_acl=source_acl)
                if doc is not None:
                    docs.append(doc)
                    pid = pr.get("id")
                    if isinstance(pid, int):
                        pr_ids.append(pid)

        if cfg.include_issues:
            issues = await api.list_issues(http, workspace, repo_slug)
            for issue in issues:
                if budget is not None and examined >= budget:
                    return docs, file_paths, pr_ids, issue_ids, skipped, False
                examined += 1
                doc = await cls._fetch_issue_doc(
                    http, workspace, repo_slug, issue, source_acl=source_acl
                )
                if doc is not None:
                    docs.append(doc)
                    iid = issue.get("id")
                    if isinstance(iid, int):
                        issue_ids.append(iid)

        return docs, file_paths, pr_ids, issue_ids, skipped, complete

    # --- full sync ------------------------------------------------------------

    @classmethod
    async def sync(cls, source: Source, run: ConnectorRun) -> FullSyncResult:
        """Full enumeration of configured Bitbucket repos (ADR-0019 §3 bootstrap).

        Captures the baseline timestamp and per-repo commit hashes **before**
        enumerating repository files/PRs/issues so nothing changing mid-sync is
        missed on the first incremental replay.
        """
        from app.core.config import get_settings

        cap = get_settings().bitbucket_fetch_max_bytes
        cfg = _parse_config(source.config)
        cache = _EmailCache()

        # 1. Capture baseline timestamp BEFORE enumeration.
        baseline_since = _utc_now_iso()

        # 2. Resolve target repositories.
        targets = await cls._resolve_target_repos(run.http, cfg)

        docs: list[FetchedDoc] = []
        repo_cursors: dict[str, dict[str, Any]] = {}
        skipped = 0

        for workspace, repo_slug, repo_meta in targets:
            full_name = f"{workspace}/{repo_slug}"
            if repo_meta is None:
                skipped += 1
                continue
            branch = cfg.branch or _default_branch_name(repo_meta)
            # Capture branch head hash BEFORE enumerating this repo's contents.
            commit_hash, committed_at = await cls._get_branch_head(
                run.http, workspace, repo_slug, branch
            )
            try:
                acl_snapshot = await cls._fetch_repo_acl(
                    run.http,
                    workspace,
                    repo_slug,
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
                pr_ids,
                issue_ids,
                repo_skipped,
                _,
            ) = await cls._enumerate_repo_full(
                run.http,
                workspace,
                repo_slug,
                commit_hash=commit_hash,
                committed_at=committed_at,
                cfg=cfg,
                source_acl=acl_snapshot.source_acl,
                cap=cap,
            )
            docs.extend(repo_docs)
            skipped += repo_skipped
            repo_cursors[full_name] = {
                "branch": branch,
                "hash": commit_hash,
                "acl_hash": acl_snapshot.acl_hash,
                "files": sorted(set(file_paths)),
                "prs": sorted(set(pr_ids)),
                "issues": sorted(set(issue_ids)),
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
        """Incremental replay over per-repo commit hashes and ``updated_on`` timestamp.

        Yields one :class:`SyncPage` per processed repository (or a single
        terminal page when no repositories are active). Emits:

        * ``deleted_external_ids`` for removed/renamed/un-ingestible files and
          deleted/revoked repositories;
        * ``stale_scope_ids`` when a repository's ACL changes (or repo is
          deleted/inaccessible), paired with budget-bounded in-run
          re-examination of that repo's corpus;
        * ``integrity=PageIntegrity.INCOMPLETE`` whenever ACL rights or a
          cascade's affected set cannot be proven complete (ACL fetch failure,
          cascade enumeration failure, truncated tree/diffstat, or budget
          exhaustion).
        """
        from app.core.config import get_settings

        cap = get_settings().bitbucket_fetch_max_bytes
        cfg = _parse_config(source.config)
        prev_since, prev_repos = _decode_cursor(cursor)
        new_since = _utc_now_iso()
        cache = _EmailCache()
        refetch_budget = _CASCADE_REFETCH_BUDGET

        targets = await cls._resolve_target_repos(run.http, cfg)
        active_names = {f"{ws}/{slug}" for ws, slug, meta in targets if meta is not None}

        # Reconcile repositories removed from config/workspace or deleted/revoked (404).
        removed_deleted: set[str] = set()
        removed_stale: set[str] = set()
        running_cursors: dict[str, dict[str, Any]] = dict(prev_repos)

        for prev_name, old_state in list(prev_repos.items()):
            if prev_name not in active_names:
                removed_deleted |= _tracked_ids_from_state(prev_name, old_state)
                removed_stale.add(_repo_scope_id(prev_name))
                running_cursors.pop(prev_name, None)

        active_targets = [(ws, slug, meta) for ws, slug, meta in targets if meta is not None]
        if not active_targets:
            yield SyncPage(
                upserts=(),
                deleted_external_ids=frozenset(removed_deleted),
                next_cursor=_encode_cursor(since=new_since, repos=running_cursors),
                stale_scope_ids=frozenset(removed_stale),
                integrity=PageIntegrity.COMPLETE,
            )
            return

        for index, (workspace, repo_slug, repo_meta) in enumerate(active_targets):
            full_name = f"{workspace}/{repo_slug}"
            repo_scope = _repo_scope_id(full_name)
            prev_state = prev_repos.get(full_name)
            branch = cfg.branch or _default_branch_name(repo_meta)

            upserts: list[FetchedDoc] = []
            deleted: set[str] = set()
            stale_scopes: set[str] = set()
            incomplete = False

            if index == 0:
                deleted |= removed_deleted
                stale_scopes |= removed_stale

            commit_hash, committed_at = await cls._get_branch_head(
                run.http, workspace, repo_slug, branch
            )

            try:
                acl_snapshot = await cls._fetch_repo_acl(
                    run.http,
                    workspace,
                    repo_slug,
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

            prev_hash = prev_state.get("hash") if isinstance(prev_state, Mapping) else None
            prev_acl_hash = prev_state.get("acl_hash") if isinstance(prev_state, Mapping) else None
            prev_files = (
                {f for f in prev_state.get("files", []) if isinstance(f, str)}
                if isinstance(prev_state, Mapping)
                else set()
            )
            prev_prs = (
                {n for n in prev_state.get("prs", []) if isinstance(n, int)}
                if isinstance(prev_state, Mapping)
                else set()
            )
            prev_issues = (
                {n for n in prev_state.get("issues", []) if isinstance(n, int)}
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
                        new_prs,
                        new_issues,
                        _,
                        enum_complete,
                    ) = await cls._enumerate_repo_full(
                        run.http,
                        workspace,
                        repo_slug,
                        commit_hash=commit_hash,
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
                        prev_prs = set(new_prs)
                        prev_issues = set(new_issues)
            else:
                # Incremental path: ACL unchanged — diff commits + updated PRs/issues.
                if cfg.include_code and isinstance(prev_hash, str) and prev_hash != commit_hash:
                    diff_entries, diff_truncated = await api.diffstat_commits(
                        run.http, workspace, repo_slug, prev_hash, commit_hash
                    )
                    if diff_entries is None or diff_truncated:
                        incomplete = True
                    if diff_entries is not None:
                        tree_entries, tree_truncated = await api.list_repo_tree(
                            run.http, workspace, repo_slug, commit_hash
                        )
                        if tree_truncated:
                            incomplete = True
                        tree_by_path: dict[str, dict[str, Any]] = {
                            str(e["path"]): e
                            for e in tree_entries
                            if isinstance(e.get("path"), str)
                        }
                        for change in diff_entries:
                            status = str(change.get("status") or "")
                            old_path = _diffstat_path(change.get("old"))
                            new_path = _diffstat_path(change.get("new"))
                            if status == "removed" and old_path is not None:
                                deleted.add(_file_external_id(full_name, old_path))
                                prev_files.discard(old_path)
                                continue
                            if status == "renamed" and old_path is not None:
                                deleted.add(_file_external_id(full_name, old_path))
                                prev_files.discard(old_path)
                            target_path = new_path or old_path
                            if target_path is None:
                                continue
                            tree_entry = tree_by_path.get(target_path)
                            if tree_entry is None:
                                deleted.add(_file_external_id(full_name, target_path))
                                prev_files.discard(target_path)
                                continue
                            doc = await cls._fetch_tree_file(
                                run.http,
                                workspace,
                                repo_slug,
                                commit_hash,
                                tree_entry,
                                source_acl=acl_snapshot.source_acl,
                                cap=cap,
                                modified_at=committed_at,
                            )
                            if doc is None:
                                # File became binary, oversized, or symlink: remove.
                                deleted.add(_file_external_id(full_name, target_path))
                                prev_files.discard(target_path)
                                continue
                            upserts.append(doc)
                            prev_files.add(target_path)

                if cfg.include_prs:
                    pulls = await api.list_pull_requests(
                        run.http, workspace, repo_slug, since=prev_since
                    )
                    for pr in pulls:
                        doc = await cls._fetch_pr_doc(
                            run.http,
                            workspace,
                            repo_slug,
                            pr,
                            source_acl=acl_snapshot.source_acl,
                        )
                        if doc is not None:
                            upserts.append(doc)
                            pid = pr.get("id")
                            if isinstance(pid, int):
                                prev_prs.add(pid)

                if cfg.include_issues:
                    issues = await api.list_issues(run.http, workspace, repo_slug, since=prev_since)
                    for issue in issues:
                        doc = await cls._fetch_issue_doc(
                            run.http,
                            workspace,
                            repo_slug,
                            issue,
                            source_acl=acl_snapshot.source_acl,
                        )
                        if doc is not None:
                            upserts.append(doc)
                            iid = issue.get("id")
                            if isinstance(iid, int):
                                prev_issues.add(iid)

            if not incomplete:
                running_cursors[full_name] = {
                    "branch": branch,
                    "hash": commit_hash,
                    "acl_hash": acl_snapshot.acl_hash,
                    "files": sorted(prev_files),
                    "prs": sorted(prev_prs),
                    "issues": sorted(prev_issues),
                }

            yield SyncPage(
                upserts=tuple(upserts),
                deleted_external_ids=frozenset(deleted),
                next_cursor=_encode_cursor(since=new_since, repos=running_cursors),
                stale_scope_ids=frozenset(stale_scopes),
                integrity=(PageIntegrity.INCOMPLETE if incomplete else PageIntegrity.COMPLETE),
            )


__all__ = ("BitbucketConnector",)
