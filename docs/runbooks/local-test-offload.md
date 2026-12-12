# Local LAN test offload runbook

Lumen Copilot keeps GitHub Actions PR CI intentionally light (path-filtered lint, typecheck, build, and fast infra/sandbox tests — see [ADR-0026](../architecture/0026-continuous-integration.md)). Heavy offline test suites (`backend` pytest and `frontend` Vitest) run locally — and can be automatically offloaded to a second laptop on your private LAN whenever it is online.

> **Why not a GitHub self-hosted runner?** This repository is **public**. Attaching a self-hosted GitHub Actions runner to a public repository allows untrusted fork PRs to execute arbitrary code on your local network. Local SSH offload gives you the speed of a second machine without exposing it to the internet.

## 1. Configure your private machine list (never committed)

Copy the placeholder template to `.env.offload.local` (ignored by `.gitignore` via `.env.*`):

```bash
cp .env.offload.example .env.offload.local
```

Edit `.env.offload.local` with your LAN host(s) in priority order:

```dotenv
OFFLOAD_HOSTS=laptop1
OFFLOAD_REQUIRE_PRIVATE_NETWORK=true
OFFLOAD_CONNECT_TIMEOUT_SECONDS=2

OFFLOAD_HOST_LAPTOP1_SSH=you@192.168.1.42
OFFLOAD_HOST_LAPTOP1_PORT=22
OFFLOAD_HOST_LAPTOP1_DIR=~/lumen-copilot-offload
```

Ensure passwordless SSH (`ssh-copy-id` / SSH agent) works to that laptop and that `python3`, `uv`, `node`, and `pnpm` are installed on it.

## 2. Check connectivity & run tests

```bash
# Verify which offload laptop will be prioritized
python scripts/test_offload.py --check

# Run ONLY the suites affected by your current branch / working tree (prioritizes LAN laptop, falls back locally)
python scripts/test_offload.py changed

# Run a specific suite
python scripts/test_offload.py backend
python scripts/test_offload.py frontend
python scripts/test_offload.py sandbox-runner
python scripts/test_offload.py all

# Force local execution or require remote offload
python scripts/test_offload.py backend --local
python scripts/test_offload.py backend --remote-only
```

## 3. Built-in leak prevention

- **Git-ignored inventory:** `.env.offload.local` (and `.env.offload`) are matched by `.gitignore`'s `.env.*` rule.
- **Private-network guard:** With `OFFLOAD_REQUIRE_PRIVATE_NETWORK=true` (the default), `scripts/test_offload.py` refuses any public IP or FQDN that resolves to a public IP, allowing only RFC1918 LAN ranges, Tailscale/CGNAT (`100.64.0.0/10`), loopback/link-local, or `.local`/`.lan`/single-label SSH aliases.
- **Secret exclusion on sync:** Only git-tracked and non-ignored modified files are archived over SSH; `.env`, `.env.*` (other than `*.example`), and `.pem`/`.key` files are explicitly stripped before transfer.
