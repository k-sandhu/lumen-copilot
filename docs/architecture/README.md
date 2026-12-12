# Architecture Decision Records

We record decisions that are **costly to reverse and not self-evident from the code** (Nygard format: *Context / Decision / Consequences*). One file per decision, `NNNN-kebab-title.md`, sequentially numbered, indexed below.

**Accepted ADRs are immutable — you supersede, you don't rewrite.** A changed decision is captured by a *new* ADR that supersedes the old one.

**When to write one:** a technology or boundary choice, a licensing constraint, a deliberate scope cut.
**When not to:** routine, reversible choices that are obvious from the code.

For a dated visual walkthrough of the decisions, supersessions, and implementation status, see the [architecture evolution HTML presentation](../presentations/architecture-evolution.html) and its [usage and evidence notes](../presentations/README.md). The presentation is an October 2, 2026 snapshot; this ADR index remains the decision catalog.

| ADR | Title | Status |
|---|---|---|
| [0001](0001-record-architecture-decisions.md) | Record architecture decisions | Accepted |
| [0002](0002-multi-harness-agent-roles.md) | Multi-harness agent role model | Accepted |
| [0003](0003-application-stack.md) | Application stack (closes OD-2) | Accepted |
| [0004](0004-architecture-boundaries-and-adapters.md) | Architecture boundaries & adapters (closes OD-3) | Accepted |
| [0005](0005-local-run-and-developer-workflow.md) | Local-run path & developer workflow (closes OD-5) | Accepted |
| [0006](0006-contract-first-parallel-implementation.md) | Contract-first, parallel front/back implementation | Accepted |
| [0007](0007-adopt-wireframe-ia-and-design-system.md) | Adopt wireframe IA & design system as the production UI target | Accepted |
| [0008](0008-conflict-free-parallel-delivery.md) | Conflict-free parallel delivery (vertical slices, serialized seams, auto-discovery) — extends 0006 | Accepted |
| [0009](0009-connector-framework-and-web-source.md) | Connector framework + Web URL source (first connector) | Accepted |
| [0010](0010-dedicated-text-search-engine.md) | Dedicated text-search engine (OpenSearch, single store) behind the retrieval seam | Accepted |
| [0011](0011-assistant-and-agent-runtime.md) | Assistant & agent-runtime — configured single-agent chat (reuses `chat_runtime`) | Accepted |
| [0012](0012-mcp-integration.md) | MCP server integration — transport, module boundary (`backend/app/mcp/`), egress | Accepted |
| [0013](0013-code-execution-sandbox.md) | Code-execution sandbox for agent-authored Python (container-per-run via a `sandbox-runner` service) | Accepted |
| [0014](0014-web-search-provider.md) | Web-search provider & egress (`web_search` agent tool — self-hosted SearXNG) | Accepted |
| [0015](0015-scheduling-and-headless-runs.md) | Scheduling & headless agent runs (celery-redbeat + a persisting run sink) | Accepted |
| [0016](0016-context-engine-and-cache-first-prompting.md) | Context engine & cache-first prompting (assembler, caching, compression, resilience, tool concurrency) | Accepted |
| [0017](0017-hierarchical-memory.md) | Hierarchical memory (org/assistant/user) with governed promotion | Accepted |
| [0018](0018-sub-agent-orchestration.md) | Sub-agent orchestration (orchestrator–worker fan-out; feeds the research epic) | Accepted |
| [0019](0019-connector-sdk-and-oauth.md) | Connector SDK, OAuth & ACL mirroring (first managed connector: Google Drive) | Accepted |
| [0020](0020-reusable-root-sandbox-sessions.md) | Reusable root-capable Python sandbox sessions | Accepted |
| [0021](0021-data-pack-connector.md) | Data packs as a connector — curated document sets as a managed source | Accepted |
| [0022](0022-group-access-model.md) | Group access model — group principals, and who a source is visible to (supersedes 0021 §5) | Accepted |
| [0024](0024-agent-tool-contract-v2.md) | Agent tool contract v2, claim-linked answers and tool-call boundary hardening (#831) | Proposed |
| [0025](0025-canonical-document-and-parser-evaluation.md) | Canonical document, provenance and structured-parser evaluation | Proposed — design only |
| [0026](0026-continuous-integration.md) | Offline backend and frontend CI gates, locked dependencies, caches, and bounded test workers | Accepted |
| [0031](0031-provider-billed-cost.md) | Provider-billed cost and per-answer spend accounting, including answer ceilings (spec 0028) | Proposed |
| [0027](0027-llm-observability-phoenix-and-metrics.md) | LLM observability and ops metrics — OpenTelemetry → Arize Phoenix (self-hosted, ELv2 exception) + Prometheus/Grafana | Accepted |
| [0029](0029-bounded-sandbox-sessions.md) | Bounded sandbox sessions by default — deployment ceilings, tenant narrowing, atomic accounting (amends 0020) | Accepted |
| [0032](0032-hosted-web-search.md) | Optional hosted web search (amends 0014) | Proposed |
| [0035](0035-direct-postgres.md) | Governed direct PostgreSQL reads | Accepted |
| [0037](0037-governed-query-boundary.md) | Live database access across enterprise networks | Accepted |
| [0039](0039-task-planning-and-single-lane-workers.md) | Task planning and single-lane workers | Accepted |
| [0040](0040-governed-analytical-lineage.md) | Governed analytical datasets and lineage | Accepted |
| [0042](0042-evidence-and-memory-boundaries.md) | Evidence in memory, compaction and delegated answers (amends 0016, 0017 and 0018) | Accepted |
| [0043](0043-enterprise-identity-sso-scim.md) | Enterprise identity & federation — per-tenant OIDC 1.0, SAML 2.0, native PKCE & SCIM 2.0 | Accepted |
| [0044](0044-configurable-approval-and-auto-approve-protocol.md) | Configurable approval posture & unified interactive HITL approval protocol | Accepted |
| [0045](0045-native-desktop-app-and-local-tool-execution.md) | Native desktop app (Tauri v2) & governed client-side tool execution | Accepted |
| [0046](0046-knowledge-factory-contract.md) | Knowledge Factory contract — audience-safe signal capture, scoped curator agent & staged promotion | Accepted |

> The remaining `.claude/` harness work (OD-6 remainder) is tracked in [../specs/0001-open-decisions.md](../specs/0001-open-decisions.md). CI (OD-7) closed through #655 and ADR-0026. Each costly, non-obvious choice gets its own ADR before code lands.
