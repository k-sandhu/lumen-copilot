# Lumen Copilot

**Lumen Copilot** is an open-source, multi-tenant enterprise Work-AI copilot — grounded chat, hybrid search, custom assistants, governed tools, and scheduled workflows where every answer is **permissioned, cited, and auditable**.

This project is also an ongoing experiment in **building and evolving a cohesive, production-grade, high-performing system with AI agents over time**. The goal is to test what it takes to continuously ship a feature-rich application at the leading edge of the field: human direction stays high-level — with granular input on architecture, external LLM providers, features, experiments, and market research — while AI agents plan, build, review, and verify across a single, self-contained repository.

## Quickstart

Everything lives in one repo and boots from a single Docker Compose stack — no external services or multi-repo setup required.

**Prerequisites:** Docker 25+ (with Compose & BuildKit) and an [OpenRouter](https://openrouter.ai/) API key (everything else ships with local-dev defaults).

```bash
git clone https://github.com/k-sandhu/lumen-copilot.git && cd lumen-copilot
cp .env.example .env                                   # add OPENROUTER_API_KEY
docker compose up --build                              # starts Postgres+pgvector, OpenSearch, Redis, MinIO, SearXNG, API, workers, UI
docker compose exec backend python -m app.auth.seed    # creates dev@acme.test / devpass
```

Open the app at **http://localhost:47180** (API docs at **http://localhost:47181/docs**).

**Optional local modes** (each enabled with one flag):
- **Run a published release (no local app builds):** `LUMEN_VERSION=v0.1.0 docker compose -f docker-compose.yml -f docker-compose.release.yml up -d` ([releases](https://github.com/k-sandhu/lumen-copilot/releases), [release runbook](docs/runbooks/releasing.md))
- **Faster daily Docker loop:** `docker compose -f docker-compose.yml -f docker-compose.fast.yml up -d --build` ([runbook](docs/runbooks/fast-local-docker.md))
- **Sandboxed Python execution:** `docker compose --profile sandbox up --build` ([runbook](docs/runbooks/sandbox-code-execution.md))
- **LLM tracing & metrics (Phoenix + Prometheus + Grafana):** set `TELEMETRY_ENABLED=true` and run `docker compose --profile observability up -d` ([runbook](docs/runbooks/observability.md))
- **Direct OpenAI / Anthropic / Google chat models:** see the [direct chat profile](docs/specs/0050-direct-chat-providers.md#local-test-deployment)
- **Private LAN test offload:** run heavy tests on a second local laptop via git-ignored `.env.offload.local` ([runbook](docs/runbooks/local-test-offload.md))

## What's inside

- **Grounded chat with verified citations** — WebSocket-streamed answers backed by source passages, evidence verification before publishing, prompt caching, and per-answer token/cost budgets.
- **Permissioned hybrid search & rich sources** — OpenSearch (BM25 + kNN) paired with Postgres row-level security across **Spaces**, file and audio/video uploads (FFmpeg + diarized transcripts), web & Google Drive connectors, and governed PostgreSQL view queries.
- **Custom assistants, tasks & schedules** — Versioned assistants with scoped knowledge and tool allow-lists, personal/shared task lists, and headless scheduled runs via Celery + RedBeat.
- **Governed tool platform & MCP** — Risk-tiered tools (T0–T3) with approval gates for consequential actions, remote MCP servers behind a shared SSRF egress guard, self-hosted SearXNG web search, a per-tenant encrypted secrets vault, and opt-in isolated Python execution.
- **Flexible LLM routing** — LiteLLM-based gateway routing through OpenRouter by default, plus optional direct chat providers and managed routes.

## How it's built (agent-first workflow)

Rather than relying on ad-hoc prompts, the repo encodes engineering best practices so AI agents can collaborate safely and maintain quality over hundreds of changes:

- **Canonical contracts & roles** — [`AGENTS.md`](AGENTS.md) (plus per-tier contracts in `backend/`, `frontend/`, and `contracts/`) defines hard boundaries and invariants; [`docs/roles/`](docs/roles/README.md) defines specialized **Planner**, **Implementer**, **Reviewer**, and **QA** roles.
- **Automated board-driven delivery** — Agents create issues, claim work, branch per issue, open PRs, review, and move items across statuses on the [Lumen Copilot project board](https://github.com/users/k-sandhu/projects/7) ([`docs/WORK_TRACKING.md`](docs/WORK_TRACKING.md)).
- **Specs, ADRs & contract-first builds** — [Architecture Decision Records](docs/architecture/) (40+) and [specs](docs/specs/) (45+) document design choices upfront; OpenAPI and WebSocket schemas in `contracts/` keep the FastAPI backend and React SPA in lockstep.
- **Invariant-driven verification** — Automated backend, frontend, negative security ([spec 0004](docs/specs/0004-security-and-domain-invariants.md)), and grounded-answer eval suites ([`docs/qa/`](docs/qa/README.md)) guard regressions as the system evolves.

## Stack at a glance

- **Backend:** Python 3.12 · FastAPI (async) · SQLAlchemy 2.0 + Alembic · Celery + RedBeat
- **Frontend:** React 18 · Vite · TypeScript · generated OpenAPI client
- **Data & infra:** PostgreSQL 16 + pgvector (RLS) · OpenSearch 2.19 · Redis 7.4 · MinIO · SearXNG
- **Observability & sandbox (opt-in):** Arize Phoenix · Prometheus · Grafana · isolated OCI `sandbox-runner`

## License

[MIT](LICENSE)
