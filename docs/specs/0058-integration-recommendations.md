# Spec 0058 — Approved connector & MCP server recommendations

- **Issue:** [#1018](https://github.com/k-sandhu/lumen-copilot/issues/1018)
- **Status:** Accepted (v1: backend recommendation API; UI surfacing is a follow-up)
- **Builds on:** [ADR-0009](../architecture/0009-connector-framework-and-web-source.md) / [ADR-0019](../architecture/0019-connector-sdk-and-oauth.md) (connector registry, managed OAuth connectors), [ADR-0012](../architecture/0012-mcp-integration.md) (MCP servers, tool namespacing and risk tiers), #575 (only enabled, ready MCP servers are usable), #576 (one effective tool-policy decision), [Spec 0004](0004-security-and-domain-invariants.md) (INV-1..INV-8)

## 1. Purpose

A user who is chatting or building an assistant often needs a source or tool they have not connected yet. They should not have to know the catalog by heart. Given a plain-language description of the task, Lumen suggests the **approved** connectors and the caller's **usable** MCP servers that would help, explains why, and says what has to happen before each one can be used.

The endpoint is **advisory and read-only**. It installs nothing, links nothing, and makes no network call. Connecting a source or registering an MCP server still goes through the existing flows, which each require an explicit user action (`POST /sources` + `POST /sources/{id}/connect`, `POST /mcp-servers`).

## 2. What can be recommended (the approved catalog)

### 2.1 Connectors

A connector type can be recommended only if **all** of these hold:

1. It is registered in the connector registry (`app.connectors.registry`).
2. It has an entry in the curated recommendation catalog (`app.domain.integration_recommendations.CONNECTOR_CATALOG`), which supplies its display name, publisher, purpose and capability keywords. A registered connector with no catalog entry is **never** recommended (fail-closed). A catalog entry for an unregistered type is a test failure.
3. If it is a **managed** connector (it exposes `oauth_spec`), the deployment has registered its OAuth app: the resolved `OAuthSpec` has a non-blank `client_id` **and** `client_secret`. If resolving the spec raises (for example, ServiceNow with no instance host), the connector counts as not approved. An unapproved connector never appears in a response, not even as "admin required".

The `scopes` returned for a managed connector are the OAuth scopes in its `OAuthSpec`. These are fixed product values, not secrets. The client id and secret are never returned.

### 2.2 MCP servers

Only the caller's **own** MCP servers in the caller's tenant are candidates, and only those that are `enabled` **and** `status = ready`. The repository filters for this in SQL (`McpServerRepository.list_enabled_for_owner`, the same read `GET /tools` uses after #575). The following are never loaded and so can never be recommended:

- servers in another tenant (INV-1);
- servers owned by another user in the same tenant (INV-2);
- disabled, pending and errored servers.

A server's discovered tools go through the tenant's effective tool policy (`effective_tool_decision`, #576):

- a tool the tenant has **disabled** is ignored for matching and never returned;
- a server whose matched tools are all disabled is not recommended.

The response never includes an MCP server's endpoint URL, auth secret reference, secret hint, last error or raw input schemas.

## 3. Matching (deterministic, no LLM, no network)

1. **Tokenize** the task. Lower-case it, split on anything that is not a letter or digit (camelCase and `snake_case` are split too), drop English stop words and tokens shorter than 2 characters, and apply a small plural stemmer (`tickets` → `ticket`, `repositories` → `repository`). URLs in the task are only tokenized. They are never fetched, resolved or probed.
2. **Connectors.** Each catalog entry has brand **names** (for example `jira`), worth 4 points each, and per-capability **keywords** (for example `issue tracking: ticket, bug, sprint…`), worth 1 point each. Each distinct matched term scores once. `matched_capabilities` lists the capability labels that matched. If only the brand name matched, it lists the entry's primary capability.
3. **MCP servers.** Each enabled tool is indexed by the tokens of its name, its description and the property names of its input schema. Generic API verbs and nouns (`get`, `list`, `search`, `id`, …) are ignored. A matched tool-name token is worth 2 points and a description or schema token 1 point. A token from the server's own name is worth 4 points. If only the server name matched, all of its enabled tools count as matched. `matched_capabilities` lists the matched tools' namespaced registry names (`mcp:<slug>:<tool>`), at most 10, so the assistant builder can add them to an allow-list directly.
4. **Ranking.** Sort by score (descending), then usable-now before not-usable-now, then `kind`, then name, then `id`. The result is capped at `limit` (default 5, maximum 20). The same task, catalog and state always give the same output.
5. **Unmet needs only.** If `connected_source_ids` are supplied (the sources already in the current chat or assistant scope), connector types already present in that scope are left out, so only unmet capabilities are suggested. Every id must be visible to the caller (§5).

## 4. Status vocabulary

| `approval_status` | Connector | MCP server |
|---|---|---|
| `connected` | A source of this type that the caller can see is connected (`pending`, `syncing` or `ready`). Managed sources are tenant-level; `web`/`s3_bucket` sources must be the caller's own. | At least one matched tool can run now: it is enabled and does not require approval. |
| `available` | Not connected, and the caller may connect it now. This means any non-managed type, or a managed type when the caller is an admin. | — |
| `admin_required` | Not connected, managed, and the caller is not an admin. An admin must connect it. | Every matched tool requires admin pre-approval (`requires_approval`) before it can run. |

`already_connected` is `true` exactly when `approval_status = connected`.

If a visible source of the type exists but is not healthy, `connection_issue` says why and the item is **not** reported as connected:

- `reauthorize_required`: the OAuth grant was revoked or expired.
- `connection_failed`: the last sync errored.
- `consent_pending`: OAuth consent never completed.

## 5. API surface, permissions & audit

`POST /api/v1/recommendations/integrations`. The request body is `IntegrationRecommendationRequest` with `extra = forbid`:

| Field | Rules |
|---|---|
| `task` | Required, 1–2000 characters, not blank after trimming. |
| `connected_source_ids` | Optional, at most 50 UUIDs, de-duplicated. |
| `limit` | Optional, 1–20, default 5. |

The response is `IntegrationRecommendationList`: `recommendation_id` plus `items[]`. Each item is an `IntegrationRecommendation`: `kind`, `id`, `name`, `publisher`, `purpose`, `scopes`, `already_connected`, `approval_status`, `connection_issue`, `reason`, `matched_capabilities`, `score`.

| Response | When |
|---|---|
| `200` | Success, including an empty `items` list when nothing matches. |
| `401` | Missing or invalid bearer token (INV-4). Tenant and owner always come from the token, never from the request. |
| `404` `source_not_found` | A `connected_source_ids` entry is missing, in another tenant (INV-1), or is someone else's non-managed source (INV-2). A durable `permission.denied` event (`attempted_action = integration.recommend`) records the denial; owner `IntegrationRecommendationService`. |
| `422` | Malformed input (INV-8): empty, blank or oversized `task`; a non-UUID id; more than 50 ids; `limit` out of range; unknown fields. |

**Audit (INV-6).** Every successful call emits `integration.recommended` (`resource_type = integration_recommendation`, `resource_id = recommendation_id`). The event commits with the request.

The metadata records the following and **never** the task text:

- `task_sha256` and `task_chars`;
- `in_scope_source_count`;
- `candidate_connector_count` and `candidate_mcp_server_count`;
- `returned`: one `{kind, id, approval_status, score}` per item.

## 6. Measurement (issue AC 3)

[~] 2026-12-12: partial. Done here:

- Every recommendation set is audited with a stable `recommendation_id`. Joining it with later `source.added` / `source.connected` / `mcp_server.registered` events by the same actor gives time-to-connect and conversion (usefulness).
- The endpoint does no network I/O and adds no startup work: the catalog is static and its keywords are stemmed lazily on first use.

Not done: an explicit 👍/👎 feedback endpoint for wrong recommendations, and the UI telemetry (discoverability, interaction timings). Residual risk: usefulness can only be inferred from conversions until the feedback surface lands.

## 7. Out of scope

- Unlisted or unregistered servers and connectors.
- Automatic installation, linking or privilege escalation.
- LLM-based ranking.
- Recommending other users' MCP servers.
- The chat or assistant-builder UI that calls this endpoint (frontend follow-up).
