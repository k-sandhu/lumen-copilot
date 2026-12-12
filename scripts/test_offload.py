#!/usr/bin/env python3
"""Private LAN test offload runner for Lumen Copilot (issue #1107).

Prioritizes developer-owned local LAN machines defined in a git-ignored env file
(`.env.offload.local`, template in `.env.offload.example`) for running heavy test
suites (`pytest`, `vitest`, `sandbox-runner`, `infra`), with automatic fallback
to local execution when no offload host is online.

Security guarantees:
- Never exposes a self-hosted runner to public GitHub Actions PRs.
- Host inventory lives only in git-ignored `.env.offload.local` (or
  `LUMEN_OFFLOAD_ENV_FILE`).
- Enforces private-network destinations by default (RFC1918, CGNAT/Tailscale,
  loopback, link-local, or private LAN hostnames) so traffic never leaks to the
  public internet.
- Syncs only git-tracked + non-ignored modified files and explicitly excludes
  all `.env*` secret files (except `*.example`) and private key files.
"""

from __future__ import annotations

import argparse
import io
import ipaddress
import os
import posixpath
import shlex
import socket
import subprocess
import sys
import tarfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

ALLOWED_PRIVATE_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),  # CGNAT / Tailscale
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),  # IPv6 ULA
    ipaddress.ip_network("fe80::/10"),  # IPv6 link-local
)
PRIVATE_LAN_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal", ".ts.net")
ALLOWED_EXAMPLE_ENV_FILES = {".env.example", ".env.offload.example"}
BLOCKED_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks")

TARGET_CHOICES = ("changed", "backend", "frontend", "sandbox-runner", "infra", "qa-tracking", "all")


@dataclass(frozen=True)
class OffloadHost:
    name: str
    ssh_target: str
    port: int = 22
    remote_dir: str = "~/lumen-copilot-offload"
    identity_file: str | None = None
    path_prefix: str | None = None


@dataclass(frozen=True)
class OffloadConfig:
    hosts: tuple[OffloadHost, ...]
    require_private_network: bool = True
    connect_timeout_seconds: int = 2
    source_path: Path | None = None


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE env file without mutating os.environ."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


def resolve_env_file(repo_root: Path = ROOT, explicit_path: str | None = None) -> Path | None:
    """Locate the private offload env file (never reading committed example files)."""
    candidate_str = explicit_path or os.environ.get("LUMEN_OFFLOAD_ENV_FILE")
    if candidate_str:
        p = Path(candidate_str).expanduser()
        return p if p.is_file() else None
    for name in (".env.offload.local", ".env.offload"):
        p = repo_root / name
        if p.is_file():
            return p
    return None


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def load_config(repo_root: Path = ROOT, explicit_env_file: str | None = None) -> OffloadConfig:
    """Load prioritized offload hosts from git-ignored env file + process env overrides."""
    env_path = resolve_env_file(repo_root, explicit_env_file)
    merged = parse_env_file(env_path) if env_path else {}
    for k, v in os.environ.items():
        if k.startswith("OFFLOAD_"):
            merged[k] = v

    require_private = _parse_bool(merged.get("OFFLOAD_REQUIRE_PRIVATE_NETWORK"), True)
    try:
        timeout = max(1, int(merged.get("OFFLOAD_CONNECT_TIMEOUT_SECONDS", "2")))
    except ValueError:
        timeout = 2

    raw_hosts = merged.get("OFFLOAD_HOSTS", "").strip()
    hosts: list[OffloadHost] = []
    if raw_hosts:
        for token in raw_hosts.split(","):
            name = token.strip()
            if not name:
                continue
            prefix = f"OFFLOAD_HOST_{name.upper().replace('-', '_')}_"
            ssh_target = merged.get(f"{prefix}SSH", "").strip()
            if not ssh_target:
                continue
            try:
                port = int(merged.get(f"{prefix}PORT", "22"))
            except ValueError:
                port = 22
            remote_dir = merged.get(f"{prefix}DIR", "~/lumen-copilot-offload").strip() or "~/lumen-copilot-offload"
            identity = merged.get(f"{prefix}KEY", "").strip() or None
            path_prefix = merged.get(f"{prefix}PATH_PREFIX", "").strip() or None
            hosts.append(
                OffloadHost(
                    name=name,
                    ssh_target=ssh_target,
                    port=port,
                    remote_dir=remote_dir,
                    identity_file=identity,
                    path_prefix=path_prefix,
                )
            )
    return OffloadConfig(
        hosts=tuple(hosts),
        require_private_network=require_private,
        connect_timeout_seconds=timeout,
        source_path=env_path,
    )


def extract_hostname(ssh_target: str) -> str:
    """Extract the host component from `[user@]host` (including bracketed IPv6)."""
    host_part = ssh_target.rsplit("@", 1)[-1].strip()
    if host_part.startswith("[") and host_part.endswith("]"):
        return host_part[1:-1]
    return host_part


def is_private_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return any(addr in net for net in ALLOWED_PRIVATE_NETWORKS if addr.version == net.version)


def is_allowed_private_host(
    ssh_target: str,
    resolver=socket.getaddrinfo,
) -> tuple[bool, str]:
    """Ensure an offload target does not point to a public internet address."""
    host = extract_hostname(ssh_target)
    if not host:
        return False, "empty hostname"

    # Literal IP check first.
    try:
        ip = ipaddress.ip_address(host)
        if is_private_ip(ip):
            return True, f"private IP {ip}"
        return False, f"public IP {ip} rejected (set OFFLOAD_REQUIRE_PRIVATE_NETWORK=false to override)"
    except ValueError:
        pass

    lower = host.lower()
    if lower == "localhost":
        return True, "localhost"

    # Attempt DNS resolution; if it resolves, every returned IP must be private.
    try:
        infos = resolver(host, None)
        ips = {ipaddress.ip_address(info[4][0]) for info in infos if info[4]}
        if ips:
            public_ips = [str(ip) for ip in ips if not is_private_ip(ip)]
            if public_ips:
                return (
                    False,
                    f"host '{host}' resolves to public IP(s) {', '.join(sorted(public_ips))}",
                )
            return True, f"resolved to private IP(s) {', '.join(sorted(str(ip) for ip in ips))}"
    except OSError:
        # Unresolved locally — allow only explicit LAN/mDNS suffixes or single-label SSH config aliases.
        if lower.endswith(PRIVATE_LAN_SUFFIXES) or "." not in lower:
            return True, f"local LAN/SSH alias '{host}'"
        return False, f"unresolved FQDN '{host}' rejected under private-network policy"

    return False, f"host '{host}' could not be verified as private"


def _strip_leading_dot_slash(path: str) -> str:
    norm = path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def is_syncable_repo_path(rel_path: str) -> bool:
    """Return True if a repo-relative file is safe to sync to a LAN offload host."""
    norm = _strip_leading_dot_slash(rel_path)
    if not norm or norm.startswith("/") or norm.startswith("../") or "/../" in norm:
        return False
    parts = norm.split("/")
    base = parts[-1]
    if base in ALLOWED_EXAMPLE_ENV_FILES:
        return True
    if base == ".env" or base.startswith(".env."):
        return False
    if any(base.lower().endswith(suffix) for suffix in BLOCKED_SECRET_SUFFIXES):
        return False
    if parts[0] in (".git", "node_modules", ".venv", "output", ".pytest_cache", ".mypy_cache"):
        return False
    return True


def classify_changed_paths(changed_paths: list[str]) -> list[str]:
    """Map changed repo-relative paths to the minimal set of test targets."""
    targets: list[str] = []

    def add(name: str) -> None:
        if name not in targets:
            targets.append(name)

    for raw in changed_paths:
        p = _strip_leading_dot_slash(raw)
        if p.startswith(("docs/qa/", "qa/")) or p in ("scripts/qa_tracking.py", "tests/test_qa_tracking.py"):
            add("qa-tracking")
        if p.startswith(("tests/", "docker/", "scripts/")) or p in (
            "docker-compose.yml",
            "docker-compose.fast.yml",
            "docker-compose.release.yml",
            ".env.example",
            ".gitignore",
        ):
            add("infra")
        if p.startswith(("sandbox_runner/", "sandbox_exec/")):
            add("sandbox-runner")
        if p.startswith(("backend/", "contracts/")):
            add("backend")
        if p.startswith(("frontend/", "contracts/")):
            add("frontend")
    return targets


def detect_changed_paths(repo_root: Path = ROOT, base_ref: str = "origin/main") -> list[str]:
    """Collect files modified vs base_ref plus local staged/unstaged/untracked changes."""
    paths: set[str] = set()
    cmds = [
        ["git", "diff", "--name-only", f"{base_ref}...HEAD"],
        ["git", "diff", "--name-only"],
        ["git", "diff", "--name-only", "--cached"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    ]
    for cmd in cmds:
        proc = subprocess.run(cmd, cwd=repo_root, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                line = line.strip()
                if line:
                    paths.add(line)
    return sorted(paths)


def build_ssh_base_args(host: OffloadHost, timeout_seconds: int) -> list[str]:
    args = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={timeout_seconds}",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-p",
        str(host.port),
    ]
    if host.identity_file:
        args.extend(["-i", str(Path(host.identity_file).expanduser())])
    args.append(host.ssh_target)
    return args


def probe_host(host: OffloadHost, config: OffloadConfig) -> tuple[bool, str]:
    """Check policy + fast SSH reachability for one offload host."""
    if config.require_private_network:
        ok, reason = is_allowed_private_host(host.ssh_target)
        if not ok:
            return False, f"blocked by private-network guard: {reason}"

    cmd = build_ssh_base_args(host, config.connect_timeout_seconds) + ["echo lumen-offload-ok"]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=config.connect_timeout_seconds + 3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"unreachable ({exc})"

    if proc.returncode == 0 and "lumen-offload-ok" in proc.stdout:
        return True, "reachable"
    err = (proc.stderr or proc.stdout).strip().splitlines()
    return False, f"ssh failed ({err[-1] if err else f'exit {proc.returncode}'})"


def select_first_reachable_host(
    config: OffloadConfig,
    only_host: str | None = None,
) -> tuple[OffloadHost | None, list[tuple[str, bool, str]]]:
    """Probe hosts in priority order and return the first reachable machine."""
    report: list[tuple[str, bool, str]] = []
    candidates = [h for h in config.hosts if not only_host or h.name == only_host]
    for host in candidates:
        ok, detail = probe_host(host, config)
        report.append((host.name, ok, detail))
        if ok:
            return host, report
    return None, report


def collect_sync_files(repo_root: Path = ROOT) -> list[str]:
    """List repo files safe to transfer (tracked + untracked non-ignored, minus secrets)."""
    proc = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    files: list[str] = []
    for line in proc.stdout.splitlines():
        rel = line.strip()
        if rel and is_syncable_repo_path(rel) and (repo_root / rel).is_file():
            files.append(rel)
    return sorted(set(files))


def create_sync_tar_bytes(repo_root: Path, rel_paths: list[str]) -> bytes:
    """Create an in-memory gzipped tar archive of safe repo files."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel in rel_paths:
            full = repo_root / rel
            if not full.is_file():
                continue
            arcname = posixpath.normpath(rel.replace("\\", "/"))
            tf.add(full, arcname=arcname, recursive=False)
    return buf.getvalue()


def remote_commands_for_targets(targets: list[str], fast: bool = False) -> list[str]:
    """Build POSIX shell commands for the requested suites on a remote offload host."""
    cmds: list[str] = []
    for target in targets:
        if target == "infra":
            cmds.append('cp -n .env.example .env 2>/dev/null || true; python3 -m unittest discover -s tests -p "test_*.py" -v')
        elif target == "qa-tracking":
            cmds.append(
                'python3 scripts/qa_tracking.py validate && python3 -m unittest discover -s tests -p "test_qa_tracking.py" -v'
            )
        elif target == "sandbox-runner":
            cmds.append(
                "(cd sandbox_runner && uv sync --locked --extra dev && uv run --extra dev ruff check lumen_sandbox_runner tests && uv run --extra dev pytest)"
            )
        elif target == "backend":
            if fast:
                cmds.append(
                    "(cd backend && uv sync --locked --extra dev && uv run --extra dev ruff check app tests && uv run --extra dev ruff format --check app tests && uv run --extra dev mypy app)"
                )
            else:
                cmds.append(
                    "(cd backend && RUN_LIVE=0 uv sync --locked --extra dev && uv run --extra dev ruff check app tests && uv run --extra dev ruff format --check app tests && uv run --extra dev mypy app && RUN_LIVE=0 uv run --extra dev pytest -n auto --dist loadfile)"
                )
        elif target == "frontend":
            if fast:
                cmds.append(
                    "(cd frontend && pnpm install --frozen-lockfile && pnpm lint && pnpm typecheck && pnpm exec vite build)"
                )
            else:
                cmds.append(
                    "(cd frontend && pnpm install --frozen-lockfile && pnpm lint && pnpm typecheck && pnpm exec vitest run && pnpm exec vite build)"
                )
    return cmds


def run_remote(
    host: OffloadHost,
    config: OffloadConfig,
    targets: list[str],
    fast: bool = False,
    repo_root: Path = ROOT,
) -> int:
    """Sync safe workspace files to the remote LAN host and stream test output."""
    files = collect_sync_files(repo_root)
    payload = create_sync_tar_bytes(repo_root, files)
    print(f"[offload:{host.name}] syncing {len(files)} files ({len(payload) / 1024:.1f} KiB) -> {host.remote_dir}")

    # Expand leading ~/ cleanly in POSIX shell without breaking spaces.
    remote_dir_expr = (
        f'"$HOME"/{shlex.quote(host.remote_dir[2:])}'
        if host.remote_dir.startswith("~/")
        else shlex.quote(host.remote_dir)
    )
    sync_script = f"set -e; mkdir -p {remote_dir_expr}; tar -xzf - -C {remote_dir_expr}"
    sync_proc = subprocess.run(
        build_ssh_base_args(host, config.connect_timeout_seconds) + [sync_script],
        input=payload,
        check=False,
    )
    if sync_proc.returncode != 0:
        print(f"[offload:{host.name}] sync failed with exit code {sync_proc.returncode}", file=sys.stderr)
        return sync_proc.returncode

    commands = remote_commands_for_targets(targets, fast=fast)
    path_setup = f'export PATH="{host.path_prefix}:$PATH"; ' if host.path_prefix else ""
    run_script = f"set -euo pipefail; {path_setup}cd {remote_dir_expr}; " + " && ".join(commands)
    print(f"[offload:{host.name}] running: {', '.join(targets)} ({'fast' if fast else 'full'})")
    proc = subprocess.run(
        build_ssh_base_args(host, config.connect_timeout_seconds) + [f"bash -lc {shlex.quote(run_script)}"],
        check=False,
    )
    return proc.returncode


def run_local(targets: list[str], fast: bool = False, repo_root: Path = ROOT) -> int:
    """Run requested suites locally as fallback when no offload host is online."""
    py = sys.executable
    steps: list[tuple[str, list[str], Path]] = []
    for target in targets:
        if target == "infra":
            steps.append(("infra", [py, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py", "-v"], repo_root))
        elif target == "qa-tracking":
            steps.append(("qa-tracking:validate", [py, "scripts/qa_tracking.py", "validate"], repo_root))
            steps.append(
                (
                    "qa-tracking:tests",
                    [py, "-m", "unittest", "discover", "-s", "tests", "-p", "test_qa_tracking.py", "-v"],
                    repo_root,
                )
            )
        elif target == "sandbox-runner":
            sr = repo_root / "sandbox_runner"
            steps.append(("sandbox-runner:ruff", ["uv", "run", "--extra", "dev", "ruff", "check", "lumen_sandbox_runner", "tests"], sr))
            steps.append(("sandbox-runner:pytest", ["uv", "run", "--extra", "dev", "pytest"], sr))
        elif target == "backend":
            be = repo_root / "backend"
            steps.append(("backend:ruff", ["uv", "run", "--extra", "dev", "ruff", "check", "app", "tests"], be))
            steps.append(("backend:format", ["uv", "run", "--extra", "dev", "ruff", "format", "--check", "app", "tests"], be))
            steps.append(("backend:mypy", ["uv", "run", "--extra", "dev", "mypy", "app"], be))
            if not fast:
                steps.append(("backend:pytest", ["uv", "run", "--extra", "dev", "pytest", "-n", "auto", "--dist", "loadfile"], be))
        elif target == "frontend":
            fe = repo_root / "frontend"
            steps.append(("frontend:lint", ["pnpm", "lint"], fe))
            steps.append(("frontend:typecheck", ["pnpm", "typecheck"], fe))
            if not fast:
                steps.append(("frontend:vitest", ["pnpm", "exec", "vitest", "run"], fe))
            steps.append(("frontend:build", ["pnpm", "exec", "vite", "build"], fe))

    env = os.environ.copy()
    env.setdefault("RUN_LIVE", "0")
    for label, cmd, cwd in steps:
        print(f"[local] {label}: {' '.join(cmd)}")
        proc = subprocess.run(cmd, cwd=cwd, env=env, check=False)
        if proc.returncode != 0:
            return proc.returncode
    return 0


def expand_targets(target: str, repo_root: Path = ROOT, base_ref: str = "origin/main") -> list[str]:
    if target == "all":
        return ["infra", "sandbox-runner", "backend", "frontend"]
    if target == "changed":
        return classify_changed_paths(detect_changed_paths(repo_root, base_ref=base_ref))
    return [target]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Lumen Copilot test suites, prioritizing private LAN offload hosts with local fallback."
    )
    parser.add_argument(
        "target",
        nargs="?",
        default="changed",
        choices=TARGET_CHOICES,
        help="Suite to run (default: changed — only suites affected by git diff vs origin/main).",
    )
    parser.add_argument("--check", action="store_true", help="Probe configured offload hosts and exit.")
    parser.add_argument("--fast", action="store_true", help="Run lint/typecheck/build only (skip heavy pytest/vitest).")
    parser.add_argument("--local", action="store_true", help="Skip offload probing and run locally.")
    parser.add_argument("--remote-only", action="store_true", help="Fail if no configured offload host is reachable.")
    parser.add_argument("--host", help="Target a specific configured offload host by name.")
    parser.add_argument("--env-file", help="Path to a private offload env file (default: .env.offload.local).")
    parser.add_argument("--base-ref", default="origin/main", help="Git ref for 'changed' target detection.")
    args = parser.parse_args(argv)

    config = load_config(ROOT, explicit_env_file=args.env_file)

    if args.check:
        if not config.hosts:
            print("No offload hosts configured. Copy .env.offload.example -> .env.offload.local to add a LAN laptop.")
            return 0
        print(f"Config source: {config.source_path or 'environment'} (private-network guard: {config.require_private_network})")
        selected, report = select_first_reachable_host(config, only_host=args.host)
        for name, ok, detail in report:
            marker = "SELECTED" if (selected and selected.name == name) else ("OK" if ok else "SKIP")
            print(f"  [{marker:8s}] {name}: {detail}")
        if not selected:
            print("No offload host reachable — runs will fall back to local execution.")
        return 0

    targets = expand_targets(args.target, ROOT, base_ref=args.base_ref)
    if not targets:
        print(f"No code/infra suites affected vs {args.base_ref} (docs-only change). Nothing to run.")
        return 0

    if not args.local and config.hosts:
        selected, report = select_first_reachable_host(config, only_host=args.host)
        if selected is not None:
            return run_remote(selected, config, targets, fast=args.fast, repo_root=ROOT)
        for name, _, detail in report:
            print(f"[offload:{name}] unavailable ({detail})")
        if args.remote_only:
            print("No offload host reachable and --remote-only was set.", file=sys.stderr)
            return 2
        print("[offload] falling back to local execution...")
    elif args.remote_only:
        print("No offload hosts configured and --remote-only was set.", file=sys.stderr)
        return 2

    return run_local(targets, fast=args.fast, repo_root=ROOT)


if __name__ == "__main__":
    raise SystemExit(main())
