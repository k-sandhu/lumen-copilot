# Spec 0054 — Slack & Microsoft Teams Bot Surface (`#1132`)

**Status:** Accepted (implemented in `#1132`)  
**Satisfies:** Stories E17 (reach surfaces), E3, E10  
**Invariants:** Spec 0004 `INV-1`, `INV-2`, `INV-3`, `INV-4`, `INV-5`, `INV-6`, `INV-8`

---

## 1. Purpose

Allow knowledge workers to mention `@lumen` (or DM the bot / invoke `/lumen`) directly in Slack and Microsoft Teams to receive permission-enforced, citation-backed Q&A and thread summaries with deep links back into Lumen Copilot — without ever leaking private documents into public channels or bypassing tenant isolation.

## 2. Webhook & Transport Authentication (`INV-4`)

### 2.1 Slack (`POST /api/v1/bots/slack/events`, `POST /api/v1/bots/slack/commands`)
- Every inbound Slack request is verified over its **exact raw HTTP body bytes** using HMAC-SHA256 (`v0=HMAC_SHA256(SLACK_BOT_SIGNING_SECRET, f"v0:{timestamp}:{raw_body}")`) with constant-time comparison (`hmac.compare_digest`).
- `X-Slack-Request-Timestamp` MUST be a valid integer within `SLACK_BOT_REPLAY_WINDOW_SECONDS` (default 300 seconds / 5 minutes) of current server UTC time.
- Missing signing secret, missing headers, stale/future timestamps, or mismatched signatures fail closed with **401 Unauthorized** — including for `url_verification` challenges.

### 2.2 Microsoft Teams (`POST /api/v1/bots/teams/messages`)
- Every inbound Bot Framework Activity request requires an `Authorization: Bearer <jwt>` token verified inside `app/auth/bot_auth.py` against Bot Framework JWKS (`TEAMS_BOT_JWKS_URL`) with asymmetric-only algorithms (`RS256/384/512`, `ES256/384/512`, `PS256` — `HS*` and `none` are unconditionally rejected).
- The token `aud` claim MUST equal `TEAMS_BOT_APP_ID` (blank config fails closed with 401), issuer MUST match Bot Framework / Entra issuers, and `exp`/`nbf` are enforced with bounded clock skew.

## 3. Zero-Trust Tenant & Principal Binding (`INV-1`, `INV-4`, `INV-5`)

1. **Tenant resolution:** Resolved strictly from the verified workspace/tenant identifier (Slack `team_id` via `SLACK_BOT_TENANT_BINDINGS` or a uniquely bound tenant `slack` source; Teams Entra `tenantId` via `TEAMS_BOT_TENANT_BINDINGS`, an enabled tenant `entra` `IdentityProvider`, or a uniquely bound tenant `msteams` source). Unmapped or ambiguous bindings fail closed.
2. **RLS binding:** Immediately after tenant resolution, the DB session binds Postgres RLS via `bind_tenant(session, tenant_id)`.
3. **Principal resolution:** Within that single resolved tenant, the invoking chat user is resolved via `UserIdentity` (`external_subject`), `User.scim_external_id`, or verified email (`UserRepository.get_by_email_casefold`).
   - Unmapped users fail closed (403) — **never** fall back to a shared, service, or admin principal.
   - Deactivated/deprovisioned users (`is_active == False`) fail closed (403) and emit a durable `permission.denied` audit record.
   - Cross-tenant emails or foreign user IDs cannot resolve outside the verified workspace's tenant (INV-1).

## 4. Audience-Safe Channel Retrieval & Ephemeral vs. Public Reply Rules (`INV-2`, `INV-3`)

Every retrieval executes strictly through `RetrievalService.search(principal=resolved_principal, ...)` — there is no unfiltered path.

A retrieved document is classified as **channel-safe (tenant-wide)** iff:
- `acl_enforced == True` and `"tenant"` is present in `acl_principals`, **or**
- `acl_enforced == False` and the document (or its collection) carries an explicit grant to the tenant's derived `"All members"` system group (`GroupKind.SYSTEM`).

All other documents (personal uploads, direct user grants, private-group grants, restricted connector ACLs) are **private/restricted**.

| Surface & Scope | Document Visibility | Behavior |
|---|---|---|
| 1:1 DM (Slack `im` / Teams `personal`) | Permitted for asker (private or shared) | Grounded cited answer returned in the private DM. |
| Slack shared channel (`app_mention` / `/lumen`) | Only tenant-wide documents | Public reply (`response_type: "in_channel"`) with cited Block Kit blocks. |
| Slack shared channel (`app_mention` / `/lumen`) | Contains any private/restricted document | **Forced ephemeral** (`response_type: "ephemeral"`) visible only to the asking user, with privacy notice. |
| Teams shared channel (`conversationType: "channel"`) | Only tenant-wide documents | Public Adaptive Card reply with cited Lumen deep links. |
| Teams shared channel (`conversationType: "channel"`) | Contains private/restricted documents | Private passages are **stripped before synthesis** so private doc titles, snippets, and IDs can **never** appear in a public channel reply. If no tenant-wide passages remain, replies with a non-disclosing redirect asking the user to DM Lumen directly (`private_sources_withheld = true`). |

## 5. Thread Summarization & Per-Tenant Admin Governance (`INV-5`, `INV-6`)

- Prompts matching thread-summary intents (e.g. `@lumen summarize this thread`, `tl;dr`, `recap this thread`) summarize the supplied/fetched thread transcript without fabricating external citations.
- Per-tenant admins (`Role.ADMIN`) inspect and toggle Slack/Teams bot enablement via `GET /api/v1/admin/bots` and `PUT /api/v1/admin/bots/{platform}` (audited via `tenant.settings_updated`). Deployment kill-switches (`SLACK_BOT_ENABLED`, `TEAMS_BOT_ENABLED`) apply as an upper bound; disabled requests fail closed with a durable `permission.denied` event.
- Every bot retrieval emits `retrieval.query` (SHA-256 query hash only — never raw question text), every reply emits `answer.generated`, and every denial emits durable `permission.denied` (`INV-6`).
