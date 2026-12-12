# 43. Enterprise Identity & Federation — Per-Tenant OIDC 1.0, SAML 2.0, Native PKCE & SCIM 2.0

- **Status:** Accepted *(spike [#1110](https://github.com/k-sandhu/lumen-copilot/issues/1110) deliverable; sponsor-committed in session, 2026-12-12)*
- **Date:** 2026-12-12
- **Builds on:** [spec 0004](../specs/0004-security-and-domain-invariants.md) (§2.1 tenancy + `0059_rls_sentinel`, §2.2 ACL model, §2.3 CC-3 identity & Keycloak default, §2.4 audit taxonomy; INV-1/2/4/5/6/8), [ADR-0004](0004-architecture-boundaries-and-adapters.md) (`backend/app/auth/` single owning module), [ADR-0010](0010-dedicated-text-search-engine.md) (OpenSearch `SearchAllowFilter` lockstep), [ADR-0019](0019-connector-sdk-and-oauth.md) (CC-C secrets vault, Redis single-use OAuth state store, SSRF egress guard, mirrored connector ACLs), [ADR-0022](0022-group-access-model.md) (`groups`/`group_members`, per-request membership resolution, immediate revocation)
- **Scope:** SPIKE — this ADR is the **only** deliverable of [#1110](https://github.com/k-sandhu/lumen-copilot/issues/1110); no product code, no migrations. It fixes the load-bearing protocol, security, schema, audit, and negative-test decisions that unblock [#1111](https://github.com/k-sandhu/lumen-copilot/issues/1111), [#1112](https://github.com/k-sandhu/lumen-copilot/issues/1112), and [#1113](https://github.com/k-sandhu/lumen-copilot/issues/1113).
- **Tracking:** [#1110](https://github.com/k-sandhu/lumen-copilot/issues/1110) (this spike) · epic [#1109](https://github.com/k-sandhu/lumen-copilot/issues/1109) · children [#1111](https://github.com/k-sandhu/lumen-copilot/issues/1111), [#1112](https://github.com/k-sandhu/lumen-copilot/issues/1112), [#1113](https://github.com/k-sandhu/lumen-copilot/issues/1113)

## Context

Today `backend/app/auth/` implements the MVP app-managed identity path defined in [spec 0004 §2.3](../specs/0004-security-and-domain-invariants.md): Argon2id email/password verification (`auth/hashing.py`) exchanging credentials for a short-lived Lumen access JWT (≤ 15 min, `sub`/`tenant_id`/`roles`/`iss`/`iat`/`exp`/`jti` in `auth/tokens.py`) plus a rotating SHA-256-hashed opaque refresh token delivered via an `httpOnly, SameSite=strict` cookie (`lumen_refresh_token`, path `/api/v1/auth` in `api/v1/auth.py`). [spec 0004 §2.3](../specs/0004-security-and-domain-invariants.md) deliberately deferred enterprise federation (`revisit-at-implementation`) while fixing **OIDC via Keycloak** as the OSS default, keeping app-managed auth as a supported fallback, and requiring `backend/app/auth/` to remain the sole token validator.

Two enterprise blockers now converge under epic [#1109](https://github.com/k-sandhu/lumen-copilot/issues/1109):

1. **Enterprise SSO & Desktop Sign-In:** Enterprise pilots require corporate SSO over **OIDC 1.0** and **SAML 2.0** (Keycloak, Okta, Microsoft Entra ID, Google Workspace) with per-tenant IdP isolation, just-in-time (JIT) provisioning, audited break-glass admin fallback, and RFC 8252 PKCE compatibility for future native desktop clients.
2. **Directory Deprovisioning & Connector Group ACLs:** [ADR-0019 §2](0019-connector-sdk-and-oauth.md) fails closed on connector group permissions (`type=group ⇒ deny`) and domain shares (`type=domain ⇒ deny`), and requires manual admin email attestation (`users.email_attested_at/by`) because Lumen lacks verified federated identities and IdP-synced groups. [ADR-0022 §8](0022-group-access-model.md) landed `groups`/`group_members` and explicitly deferred SCIM/directory-driven membership. Unblocking Google Drive, M365, Slack, and Confluence group ACLs requires **SCIM 2.0** user/group provisioning wired directly into `ADR-0022` and `ADR-0019`'s single `INV-2` retrieval chokepoint.

What already exists and is reused directly — not re-derived:

- **Single identity boundary (`ADR-0004` §6):** `backend/app/auth/` owns all token validation, credential verification, and federation protocol logic. No new boundary row in `AGENTS.md` is required.
- **Guarded Postgres RLS (`spec 0004 §2.1`, migration `0059_rls_sentinel`):** Every tenant-scoped table enforces `ENABLE + FORCE ROW LEVEL SECURITY` with the guarded sentinel expression (`current_setting('app.tenant_id', true) = 'bypass' OR tenant_id = NULLIF(NULLIF(current_setting('app.tenant_id', true), ''), 'bypass')::uuid`), armed per transaction by `app.db.tenant_context` (`bind_bypass` for narrow pre-identity lookups, then `bind_tenant` immediately once the tenant resolves).
- **Encrypted secrets vault (`#209`, CC-C):** `SecretsService` + `secrets` (AES-256-GCM envelope encryption, write-only surface, `secret.accessed` audit on in-process plaintext reads, `*_secret_ref` FK pattern established by `mcp_servers` and `sources`).
- **SSRF-hardened egress & single-use Redis flow state (`ADR-0019 §1`):** `backend/app/net/egress.py` (HTTPS-only, private-range block, DNS resolve-all/reject-any) and atomic `GETDEL` single-use Redis state handles (`connectors/oauth.py`).
- **Lockstepped `INV-2` chokepoints (`ADR-0010`, `ADR-0019`, `ADR-0022`):** `retrieval/permissions.AllowSet`, `retrieval/queries._document_permitted`, and `search/filters.SearchAllowFilter` already intersect `acl_principals` (JSONB array / OpenSearch `keyword` array) and resolve `group_ids` per request from Postgres without caching membership in tokens.

## Decision

### 1. Lumen-Issued Session Boundary & Immediate Revocation

- **Lumen remains the sole API token issuer.** Regardless of whether a user signs in via local password, OIDC 1.0, SAML 2.0, or Native Desktop PKCE, `backend/app/auth/` validates the external assertion/ID token at the login boundary and mints Lumen's own short-lived access JWT (≤ 15 min) + rotating opaque refresh token. External IdP access/ID tokens are **never** accepted directly as bearer credentials on `/api/v1/*` routes and are **never** persisted.
  - *Why:* `Principal(user_id, tenant_id, roles)` and `verify_access_token` stay uniform across every downstream module (`api/`, `services/`, `retrieval/`, `realtime/`); `tenant_id` and `roles` are always authoritative Lumen state; and revoking a user takes effect immediately rather than waiting for an external IdP token's lifetime.
- **Closing the ≤ 15 min access-JWT revocation gap:**
  - `users` gains `is_active` (boolean, default `true`), `deprovisioned_at` (timestamptz, nullable), and `token_version` (bigint, default `1`, monotonically incremented on deprovisioning, admin disable, role demotion, password reset, or forced logout-all).
  - Lumen access JWTs add `tv` (integer `token_version`) and `am` (`auth_method ∈ {local, oidc, saml, break_glass}`).
  - On deactivation or forced revocation, the service commits the DB change and writes a Redis revocation watermark (`auth:user_revoked:<tenant_id>:<user_id>` → `{inactive: bool, min_tv: int}`, TTL = `access_token_ttl_seconds + 300s`).
  - Inside `backend/app/auth/`, bearer verification checks the revocation watermark (falling back to an indexed Postgres read of `(is_active, token_version)` if Redis is unreachable — **never** failing open). Any token with `inactive=true` or `jwt.tv < min_tv` fails closed with `InvalidTokenError` (401, INV-4).
  - Deactivation simultaneously bulk-revokes all `refresh_tokens` for the user and publishes a disconnect signal on `backend/app/realtime/` so active WebSocket streams terminate immediately.
- **Module layout (strictly honoring ADR-0004):**
  - `backend/app/auth/`: `oidc.py` (discovery, PKCE, code exchange, ID-token verification), `jwks.py` (JWKS cache + thumbprint pinning), `saml.py` (AuthnRequest builder, XML-hardened Response/Assertion verification, replay check), `state.py` (Redis `GETDEL` single-use SSO/desktop flow store), `scim_auth.py` (SCIM bearer-token hashing & verification), `revocation.py` (Redis watermark + DB fallback).
  - `backend/app/services/`: `identity_provider_service.py` (admin CRUD for IdPs, domains, auth policy, SCIM tokens), `sso_service.py` (discover, start, callback, linking, JIT, desktop exchange), `scim_service.py` (SCIM Users/Groups CRUD + deprovisioning + external-group sync).
  - No module outside `backend/app/auth/` imports `jwt`, parses SAML XML, verifies OIDC signatures, or hashes/verifies SCIM or refresh tokens.

### 2. Per-Tenant OIDC 1.0 Federation

- **Flow:** OIDC 1.0 **Authorization Code + PKCE (`S256`, RFC 7636)** + mandatory **`nonce`**. Implicit and hybrid response types (`token`, `id_token`, `code id_token`) are **forbidden**.
- **Tenant & domain routing (without account enumeration):**
  - Each tenant claims corporate email domain(s) in `tenant_domains` verified via DNS TXT record (`_lumen-verify.<domain> = lumen-verify=<token>`) or explicit operator bootstrap in `local`/single-tenant deployments. **Unverified domains cannot route SSO or authorize JIT provisioning** (prevents cross-tenant domain hijacking, INV-1).
  - Two initiation entry points:
    1. **Email discovery:** `POST /api/v1/auth/sso/discover` (`{email}`) extracts the case-folded domain, looks up a *verified* `tenant_domains` row whose tenant has an enabled IdP, and returns `{mode: "oidc"|"saml", provider_id, tenant_slug}` (or `{mode: "local"}` when no verified SSO domain matches — never disclosing whether a specific user email exists).
    2. **Direct tenant-slug initiation:** `GET /api/v1/auth/sso/{tenant_slug}/start` (and `GET /api/v1/auth/sso/providers/{provider_id}/start`) for bookmarked corporate login URLs.
- **Client credentials in CC-C vault:**
  - Confidential OIDC client secrets are stored exclusively via `SecretsService.store_secret(..., kind=SecretKind.IDP_OIDC)` (widening `ck_secrets_kind` with `'idp_oidc'` and `'idp_saml'`), referenced via `identity_providers.client_secret_ref` (`FK → secrets.id ON DELETE SET NULL`).
  - Plaintext is retrieved in-process only inside the token-exchange path via `get_secret_plaintext(..., accessor=AuditActor.system())`, emitting `secret.accessed` (INV-6). Client secrets never appear in `identity_providers`, logs, audit metadata, or API responses.
- **Discovery & SSRF discipline:**
  - Discovery (`<issuer>/.well-known/openid-configuration`), token exchange, and JWKS fetches use `backend/app/net/egress.py` (HTTPS-only, private/loopback/link-local/metadata IP ranges blocked, DNS resolve-all/reject-any).
  - Exception strictly scoped to `environment == "local"`: an explicit opt-in (`OIDC_ALLOW_PRIVATE_EGRESS_HOSTS`, e.g., `keycloak`) permits dialing the local Docker Compose Keycloak container over HTTP/private DNS; blank-refused outside `local`.
  - Discovery validation requires the document's `issuer` to match the configured `identity_providers.issuer_url` verbatim (RFC 8414 exact match), requires `https://` on all returned endpoints (outside `local`), and caches the validated snapshot in Redis (TTL 15 min) plus last-known-good columns on `identity_providers`.
- **JWKS caching, pinning & strict ID-token verification (all fail closed → 401):**
  - JWKS keys are fetched from the discovery-validated `jwks_uri` over the guarded client and cached in Redis (keyed by `(tenant_id, provider_id)`, TTL 15 min). An unknown `kid` triggers at most one forced refresh per 60-second cooldown window per provider (blocks JWKS cache-busting DoS).
  - Optional per-IdP `pinned_key_thumbprints` (RFC 7638 JWK SHA-256 thumbprints): when non-empty, signing keys whose thumbprint is not in the pinned set are rejected even if served by `jwks_uri`.
  - **Allowed signing algorithms:** `RS256`, `RS384`, `RS512`, `ES256`, `ES384`, `ES512`, `PS256` only. `HS*` and `none` are unconditionally rejected.
  - **Mandatory claims:**
    - `iss` === configured `identity_providers.issuer_url` (cross-tenant issuer mismatch fails closed);
    - `aud` contains `identity_providers.client_id`; if `aud` has multiple entries, `azp` MUST equal `client_id`;
    - `exp` > `now - clock_skew` and `iat` ≤ `now + clock_skew` (`clock_skew_seconds` default `60`, bounded `[0, 120]`);
    - `nonce` === single-use `nonce` from the consumed Redis state record;
    - `sub` non-empty;
    - Verified email claim present (rules per vendor below); **unverified email always fails closed**.
- **Single-use server-side flow state:**
  - `state` is an opaque 256-bit handle (`secrets.token_urlsafe(32)`) keyed in Redis (TTL ≤ 10 min) holding `{tenant_id, provider_id, pkce_verifier, nonce, redirect_uri, client_type, desktop_code_challenge?, desktop_redirect_uri?, device_id?, initiated_at}`.
  - Atomically consumed via `GETDEL` before contacting the IdP token endpoint. Missing, expired, replayed, or tampered `state` fails closed with zero outbound exchange.
- **Supported OIDC provider profiles:**

| Provider | Issuer & Tenant Pinning | Email Verification Rule | Notes |
|---|---|---|---|
| **Keycloak** *(local dev default, spec 0004 §2.3)* | `https://<host>/realms/<realm>` (one realm per tenant in dev/OSS deployments) | Requires `email_verified === true` | Optional Compose profile (`--profile sso`) ships a pre-seeded `lumen-dev` realm (users, groups, client) for live QA; pytest uses deterministic offline RSA JWK fixtures. |
| **Okta** | `https://<org>.okta.com` or `https://<org>.okta.com/oauth2/<authz_server_id>` | Requires `email_verified === true` | Supports `groups` claim and native SCIM 2.0 provisioning. |
| **Microsoft Entra ID** | Single-tenant `https://login.microsoftonline.com/<entra_tenant_id>/v2.0` **required**; `tid` claim MUST equal configured `entra_tenant_id`. Multi-tenant `/common` and `/organizations` issuers are **rejected**. | Prefers verified `email` (`xms_edov === true` or `email_verified === true`); falls back to `preferred_username` only when domain matches a verified `tenant_domains` entry and account is not an external `#EXT#` guest. | Uses `oid` (immutable per Entra tenant) as `external_subject` when present, falling back to `sub`. |
| **Google Workspace** | `https://accounts.google.com` + **mandatory `hd` (hosted domain) pinning** against `identity_providers.allowed_hosted_domains` (subset of verified `tenant_domains`). | Requires `email_verified === true` AND `hd ∈ allowed_hosted_domains`. | Missing or mismatched `hd` (e.g., consumer `@gmail.com` or another Workspace org) is unconditionally rejected (INV-1/INV-4). |

### 3. Native Desktop PKCE Compatibility (RFC 8252 & Device-Bound Refresh Tokens)

Web SPA sessions keep the existing `httpOnly, SameSite=strict, Secure` refresh cookie (`lumen_refresh_token`, path `/api/v1/auth`). Native desktop clients (Electron / Tauri / macOS / Windows) cannot share the system browser's cookie jar and MUST follow RFC 8252 (OAuth 2.0 for Native Apps):

- **System browser only — no embedded WebViews** (RFC 8252 §8.12).
- **Double-PKCE backend-brokered handoff (works identically for OIDC *and* SAML 2.0):**
  1. Desktop app generates a client PKCE pair (`desktop_verifier`, `desktop_challenge`, `S256`), a client `state`, and binds either:
     - an **ephemeral loopback listener** `http://127.0.0.1:<port>/callback` or `http://[::1]:<port>/callback` (**recommended**, OS-assigned ephemeral port, loopback IP literals only — never `0.0.0.0` or wildcard DNS), or
     - a deployment-allow-listed **custom URI scheme** (`lumen-copilot://auth/callback`) where loopback is unavailable.
  2. Desktop opens the system browser to `GET /api/v1/auth/sso/providers/{provider_id}/start?client_type=desktop&redirect_uri=...&code_challenge=...&code_challenge_method=S256&client_state=...&device_id=...`.
  3. Lumen validates `redirect_uri` strictly against loopback (`127.0.0.1`/`[::1]` + exact `/callback` path) or the exact configured custom-scheme allow-list, stores `desktop_code_challenge`, `desktop_redirect_uri`, `client_state`, and `device_id` in the server-side Redis flow state, and runs the normal backend-to-IdP OIDC or SAML flow.
  4. On IdP callback success, Lumen **never** places tokens in the redirect URL. It mints a **single-use, 60-second opaque exchange code** (256-bit random in Redis, bound to `{tenant_id, user_id, desktop_code_challenge, desktop_redirect_uri, device_id, auth_method}`) and redirects the system browser to `<desktop_redirect_uri>?code=<exchange_code>&state=<client_state>`.
  5. Desktop calls `POST /api/v1/auth/desktop/exchange` (`{code, code_verifier, redirect_uri, device_id, device_name}`). Lumen atomically consumes `code` (`GETDEL`), verifies `S256(code_verifier) == desktop_code_challenge` and exact `redirect_uri`/`device_id` equality, and returns `{access_token, expires_in, refresh_token, refresh_expires_in}` in the JSON body (no cookie set).
- **Device-bound rotating refresh tokens & reuse detection:**
  - Desktop stores the refresh token exclusively in the OS keychain (macOS Keychain, Windows DPAPI/Credential Manager, Linux Secret Service).
  - `refresh_tokens` tracks `family_id`, `client_type ∈ {web, desktop}`, `device_id` (non-null for `desktop`), `device_name`, and `last_used_at`.
  - Desktop refreshes via `POST /api/v1/auth/desktop/refresh` (`{refresh_token, device_id}`). Presenting a mismatched `device_id` or a previously rotated (already-revoked) refresh token triggers **family-wide revocation** of every token sharing `family_id`, returns `401`, and emits `auth.session_revoked` (`reason=refresh_token_reuse_detected`, INV-6). Web cookie `/api/v1/auth/refresh` enforces the same `family_id` reuse detection.

### 4. SAML 2.0 SP-Initiated SSO

- **SP-initiated only:** `AuthnRequest` over `HTTP-Redirect` binding; `Response` over `HTTP-POST` binding to `POST /api/v1/auth/saml/{provider_id}/acs`. **Unsolicited IdP-initiated SAML is rejected** (no valid `InResponseTo` → 401) to prevent login CSRF and cross-tenant session fixation.
- **Metadata & SP credentials:**
  - Per-provider SP metadata exposed at `GET /api/v1/auth/saml/{provider_id}/metadata` (SP Entity ID, ACS URL, optional SP signing certificate).
  - IdP configuration stores `saml_entity_id`, `saml_sso_url`, `saml_idp_certs` (ordered list of PEM X.509 certificates to support zero-downtime IdP cert rollover), `saml_nameid_format`, and `saml_attribute_mapping` (`email`, `external_id`, `display_name`, `groups`). Optional SP signing/decryption private keys live exclusively in the CC-C vault (`SecretKind.IDP_SAML`, referenced via `saml_sp_key_secret_ref`).
  - Admin IdP metadata XML import (file upload or one-shot fetch via `app/net/egress.py`) parses with DTDs, external entities (`XXE`), and XSLT strictly disabled.
- **Strict verification checklist (inside `backend/app/auth/saml.py`, all fail closed → 401):**
  1. **XML Signature Wrapping (XSW) & XXE defense:** Disallow DTDs/external entities/comments-in-IDs; require exactly **one** `<saml:Assertion>` inside `<samlp:Response>`; verify cryptographic signature over the exact root `<Response>` or exact single `<Assertion>` and **extract all attributes solely from the cryptographically verified subtree** (never from unsigned sibling nodes).
  2. **Signature & digest algorithms:** Require `RSA-SHA256` / `ECDSA-SHA256` (or stronger) and `SHA-256` digests; reject `SHA-1`, unsigned assertions, and expired/unconfigured certificates.
  3. **`InResponseTo` & tenant binding:** Atomically consume (`GETDEL`) the SP-initiated request record from Redis (TTL ≤ 10 min) keyed by `InResponseTo`; verify `provider_id`, `tenant_id`, and `acs_url` match the callback route.
  4. **Issuer, Audience, Recipient, Conditions:**
     - `Issuer` === `identity_providers.saml_entity_id`;
     - `SubjectConfirmationData/@Recipient` === exact provider ACS URL;
     - `Conditions/AudienceRestriction` contains Lumen's SP Entity ID;
     - `NotBefore` / `NotOnOrAfter` hold within `±clock_skew_seconds` (default 60s, max 120s).
  5. **Assertion replay protection:** Store `SHA-256(provider_id || ":" || assertion_id)` in Redis via atomic `SET NX EX` with TTL `max(NotOnOrAfter - now + clock_skew, 900s)`. A duplicate `Assertion/@ID` is rejected with `401` and audited (`auth.login_failed`, `reason=saml_assertion_replay`).

### 5. Account Linking, JIT Provisioning, Identity Attestation & Break-Glass Fallback

- **Immutable subject binding (`user_identities`):**
  - Every federated user binds `(tenant_id, provider_id, external_subject) → user_id`. After initial linking, subsequent SSO logins resolve strictly by `(tenant_id, provider_id, external_subject)` — never by mutable email alone — so corporate email renames preserve user ownership, grants, and audit continuity.
- **Linking pre-existing local accounts (MVP → SSO migration):**
  - When an unlinked `(provider_id, external_subject)` authenticates with a verified email matching an existing active `users` row in **the same tenant**, Lumen links them **if and only if**:
    1. Email is IdP-verified (§2 / §4 rules);
    2. Email domain matches a **verified** `tenant_domains` entry for that tenant;
    3. `identity_providers.allow_email_linking = true`;
    4. The target user is `is_active = true` and not already linked to a different `external_subject` on the same provider.
  - Linking inserts `user_identities`, sets `users.email_attested_at = now()` and `email_attestation_source = 'idp_sso'`, and emits **`user.identity_linked`** (INV-6). Cross-tenant linking is impossible (all queries are tenant-bound after provider resolution).
- **Superseding manual identity attestation (`ADR-0019 §2`):**
  - Users linked via verified SSO or provisioned via authenticated SCIM 2.0 receive `email_attested_at = now()` (`email_attestation_source = 'idp_sso' | 'scim'`), automatically qualifying for `ADR-0019` connector ACL user mapping without manual admin attestation. Manual admin attestation (`POST /admin/members/{id}/attest-identity`) remains supported for local-only tenants; any email update clears `admin_manual` attestations in the same write.
- **Just-In-Time (JIT) provisioning:**
  - Enabled per IdP via `jit_enabled` (default `true`; tenants using SCIM as their sole directory authority can set `jit_enabled = false` so unprovisioned users are rejected).
  - When `jit_enabled = true` and no linked or linkable user exists:
    - Verified email domain MUST belong to the tenant's verified `tenant_domains`;
    - Creates `users` row with `password_hash = NULL`, `auth_source = 'oidc'|'saml'`, `roles = ['member']` (**least privilege by default**; elevated roles `admin`/`security` are assigned via explicit admin action or an opt-in, strictly allow-listed `role_claim_mapping` — never defaulted from raw IdP claims), `is_active = true`, `email_attested_at = now()`, `email_attestation_source = 'idp_sso'`;
    - Creates `user_identities` row and emits **`user.jit_provisioned`** + **`auth.login`** in the same transaction (INV-6).
  - **Deprovisioned users stay denied:** If a matched user has `is_active = false`, SSO login fails closed (`401`, audited `auth.login_failed`, `reason=user_deprovisioned`). JIT never silently reactivates a deactivated user.
- **Tenant auth policy & audited break-glass local admin fallback:**
  - `tenant_auth_policies.auth_mode ∈ {'local_only', 'sso_optional', 'sso_enforced'}` (default `local_only`).
  - **Anti-lockout precondition:** Transitioning to `sso_enforced` is rejected (`409`) unless the tenant has at least one enabled IdP **and** at least one active `Role.ADMIN` user with `is_break_glass = true` and a non-null Argon2id `password_hash`.
  - Under `sso_enforced`:
    - `POST /api/v1/auth/login` denies all non-break-glass users (fail closed, emitting `auth.login_failed` with `reason=sso_enforced` for known tenant users);
    - Designated break-glass admins (`is_break_glass = true` AND `Role.ADMIN` AND `is_active = true`, capped at `break_glass_max_admins`, default 2) may still authenticate with Argon2id email+password;
    - Break-glass sessions carry `am='break_glass'`, standard ≤ 15 min access TTL, a shortened non-extending refresh ceiling (≤ 1 hour), and emit the dedicated high-alert **`auth.break_glass_login`** audit event (INV-6) so `Role.SECURITY` and SIEM alerting observe every emergency login.

### 6. SCIM 2.0 Provisioning & External Group ACL Expansion

- **SCIM 2.0 wire surface (RFC 7643 / RFC 7644, `application/scim+json`):**
  - Discovery: `GET /scim/v2/ServiceProviderConfig`, `GET /scim/v2/Schemas`, `GET /scim/v2/ResourceTypes`.
  - Users: `GET/POST /scim/v2/Users`, `GET/PUT/PATCH/DELETE /scim/v2/Users/{id}` (`filter` supports `userName eq`, `externalId eq`; `PATCH` supports `add`/`replace`/`remove` on `active`, `userName`, `emails`, `name`).
  - Groups: `GET/POST /scim/v2/Groups`, `GET/PUT/PATCH/DELETE /scim/v2/Groups/{id}` (`filter` supports `displayName eq`, `externalId eq`; `PATCH` supports incremental member `add`/`remove`/`replace` required by Microsoft Entra ID and Okta).
  - Cross-tenant or unknown IDs return RFC 7644 error envelopes with HTTP **`404`** (never `403`, INV-1).
- **Per-tenant SCIM 2.0 bearer tokens (`scim_tokens`):**
  - Admin-only (`Role.ADMIN`, INV-5) minting and revocation via `/api/v1/admin/identity/scim-tokens`.
  - Token format: opaque 256-bit random secret with a non-secret display prefix (`lmn_scim_<8char>_<secret>`), shown **once** at creation; only `SHA-256(raw_token)` and `token_prefix` are stored at rest (zero plaintext in DB/logs/audit).
  - Up to **2 active tokens per tenant** for zero-downtime rollover, with optional `expires_at` and immediate revocation (`revoked_at`).
  - Verified strictly in `backend/app/auth/scim_auth.py` (INV-4): narrow `bind_bypass` hash lookup → verify `revoked_at IS NULL`, unexpired, and `tenant_auth_policies.scim_enabled = true` → immediately re-scope transaction via `bind_tenant(session, token.tenant_id)`.
  - **Strict token separation:** SCIM bearer tokens are rejected on `/api/v1/*` routes (`401`), and user JWTs are rejected on `/scim/v2/*` routes (`401`).
- **Immediate deprovisioning (`PATCH active=false` or `DELETE /scim/v2/Users/{id}`):**
  - Hard-deleting a user row is **not** performed via SCIM (preserves audit trail and document ownership provenance); `DELETE` performs full deactivation.
  - Inside one tenant-bound transaction:
    1. Set `users.is_active = false`, `deprovisioned_at = now()`, `token_version = token_version + 1`;
    2. Delete all `group_members` rows for `(tenant_id, user_id)` so every group grant and mirrored connector group ACL excludes the user immediately;
    3. Bulk-revoke all active `refresh_tokens` for `(tenant_id, user_id)`;
    4. Emit `scim.user_deprovisioned` + `auth.session_revoked` (INV-6).
  - Immediately post-commit: publish Redis revocation watermark (`inactive=true, min_tv=new_tv`) and WebSocket disconnect event on `realtime/`.
  - Safety rail: SCIM refuses (`409`) to deactivate the last active break-glass admin while `auth_mode == 'sso_enforced'`.
- **External-group-to-Lumen-group sync feeding `ADR-0022` and `ADR-0019` mirrored connector ACLs:**
  - `groups.kind` widens from `('user', 'system')` to `('user', 'system', 'external')`. SCIM-managed groups carry `kind='external'`, `external_id` (IdP group ID), optional `external_email` (case-folded group email — e.g., Google Groups `eng@acme.com` or M365 mail-enabled groups), `external_synced_at`, and `sync_stale`.
  - Membership of `kind='external'` groups is **SCIM-authoritative**: manual Admin UI member add/remove on `kind='external'` groups is rejected (`409`) so local edits cannot drift from the directory and escalate external ACLs. Admins *can* still grant Lumen collections/sources to `kind='external'` groups via `ADR-0022`. Nested groups remain unsupported/fail-closed in v1 (`ADR-0022 §8`).
  - **Widening `ADR-0019` mirrored ACLs with zero new retrieval branches and zero OpenSearch mapping changes:**
    1. **Connector principal vocabulary:** `documents.acl_principals` (and OpenSearch `acl_principals` keyword array) widens from `{user:<uuid>, tenant}` to `{user:<uuid>, group:<lumen_group_uuid>, domain:<verified_domain>, tenant}`.
    2. **Ingestion (`map_acl` + `AclMappingContext`):** `AclMappingContext` receives the tenant's frozen snapshot of active, non-stale `kind='external'` groups (indexed by case-folded `external_email` and `external_id`) plus verified `tenant_domains`:
       - External group ACL entry (Google Drive `type=group` email, M365/Entra group `objectId`, Slack user-group/channel group, Confluence group) → `group:<lumen_group_uuid>` iff it matches an active, non-stale `kind='external'` group in this tenant. **Unmapped, deleted, or stale external group ⇒ fail closed (emit nothing)** and increment `unmapped_acl_count`.
       - External domain-wide ACL entry (Google Drive `type=domain`) → `domain:<domain>` iff `<domain>` is a **verified** `tenant_domains` entry for this tenant; otherwise fail closed.
    3. **Retrieval (`AllowSet` — single `INV-2` chokepoint):**
       - `GroupRepository.group_ids_for_user(tenant_id, user_id)` (already executed once per request, never cached in tokens — `ADR-0022 §7`) returns both:
         - `group_ids`: all active groups for the user + derived `system` group (feeds the `acl_enforced=false` grant branch);
         - `active_external_group_ids`: the subset of `kind='external'` groups where `sync_stale = false`, `tenant_auth_policies.scim_enabled = true`, and (when `scim_reconcile_max_age_hours` is configured) `external_synced_at >= now() - window`.
       - Note on push-based SCIM freshness: SCIM IdPs (Okta/Entra) push group updates on membership change and do not necessarily touch unchanged groups on a timer. Therefore, an external group remains admissible while SCIM is enabled and `sync_stale = false` (with an optional tenant-configured `scim_reconcile_max_age_hours` ceiling for tenants running scheduled directory reconciliation), while **disabling SCIM, flagging `sync_stale = true`, deleting the group, or removing the user from `group_members` excludes `group:<lumen_group_uuid>` on the very next request without re-indexing any documents**.
       - `AllowSet.acl_principals` becomes:
         - `user:<user_id>`
         - `tenant`
         - `group:<gid>` for each `gid ∈ active_external_group_ids`
         - `domain:<verified_domain>` iff the user's attested email domain is in verified `tenant_domains` (excluding cross-domain guest members!).
       - Both `retrieval/queries._document_permitted` and `search/filters.SearchAllowFilter` already evaluate the exact `acl_principals` intersection + `acl_synced_at` freshness range on the `acl_enforced=true` branch (`ADR-0019 §2`), so both stores stay in lockstep with zero predicate divergence.

### 7. Database Schema Sketches (RLS-Backed)

Every new tenant-scoped table below carries `tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE` (indexed) and enforces the exact `0059_rls_sentinel` guarded RLS policy:

```sql
ALTER TABLE <table_name> ENABLE ROW LEVEL SECURITY;
ALTER TABLE <table_name> FORCE ROW LEVEL SECURITY;

CREATE POLICY tenant_isolation ON <table_name>
  USING (
    current_setting('app.tenant_id', true) = 'bypass'
    OR tenant_id = NULLIF(NULLIF(current_setting('app.tenant_id', true), ''), 'bypass')::uuid
  )
  WITH CHECK (
    current_setting('app.tenant_id', true) = 'bypass'
    OR tenant_id = NULLIF(NULLIF(current_setting('app.tenant_id', true), ''), 'bypass')::uuid
  );
```

#### New tables

```sql
-- 1. Per-tenant authentication & provisioning posture (1:1 with tenants)
CREATE TABLE tenant_auth_policies (
    tenant_id                   UUID PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
    auth_mode                   VARCHAR(20) NOT NULL DEFAULT 'local_only'
                                  CHECK (auth_mode IN ('local_only', 'sso_optional', 'sso_enforced')),
    default_idp_id              UUID NULL, -- FK added after identity_providers
    scim_enabled                BOOLEAN NOT NULL DEFAULT FALSE,
    scim_reconcile_max_age_hours INTEGER NULL
                                  CHECK (scim_reconcile_max_age_hours IS NULL OR scim_reconcile_max_age_hours >= 1),
    break_glass_max_admins      INTEGER NOT NULL DEFAULT 2
                                  CHECK (break_glass_max_admins BETWEEN 1 AND 5),
    updated_by                  UUID NULL REFERENCES users(id) ON DELETE SET NULL,
    created_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 2. Verified corporate email domains owned by a tenant
CREATE TABLE tenant_domains (
    id                          UUID PRIMARY KEY,
    tenant_id                   UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    domain                      VARCHAR(255) NOT NULL, -- stored lowercased, ASCII/punycode
    verification_token          VARCHAR(128) NOT NULL,
    verification_method         VARCHAR(24) NOT NULL DEFAULT 'dns_txt'
                                  CHECK (verification_method IN ('dns_txt', 'operator_bootstrap')),
    verified_at                 TIMESTAMPTZ NULL,
    verified_by                 UUID NULL REFERENCES users(id) ON DELETE SET NULL,
    created_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_tenant_domains_tenant_domain UNIQUE (tenant_id, domain)
);
-- A verified domain can belong to at most one tenant globally (prevents domain hijacking).
CREATE UNIQUE INDEX uq_tenant_domains_verified_global
    ON tenant_domains (lower(domain))
    WHERE verified_at IS NOT NULL;
CREATE INDEX ix_tenant_domains_tenant ON tenant_domains (tenant_id);

-- 3. Per-tenant OIDC / SAML identity provider configurations
CREATE TABLE identity_providers (
    id                          UUID PRIMARY KEY,
    tenant_id                   UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    name                        VARCHAR(120) NOT NULL,
    protocol                    VARCHAR(10) NOT NULL CHECK (protocol IN ('oidc', 'saml')),
    provider_vendor             VARCHAR(32) NOT NULL
                                  CHECK (provider_vendor IN (
                                    'keycloak', 'okta', 'entra', 'google_workspace',
                                    'generic_oidc', 'generic_saml'
                                  )),
    enabled                     BOOLEAN NOT NULL DEFAULT FALSE,
    -- OIDC fields
    issuer_url                  TEXT NULL,
    client_id                   VARCHAR(255) NULL,
    client_secret_ref           UUID NULL REFERENCES secrets(id) ON DELETE SET NULL,
    scopes                      JSONB NOT NULL DEFAULT '["openid","email","profile"]'::jsonb,
    allowed_hosted_domains      JSONB NULL, -- required non-empty for google_workspace
    entra_tenant_id             VARCHAR(64) NULL, -- required for entra
    pinned_key_thumbprints      JSONB NULL, -- optional RFC 7638 JWK SHA-256 allow-list
    discovery_snapshot          JSONB NULL,
    discovery_fetched_at        TIMESTAMPTZ NULL,
    -- SAML 2.0 fields
    saml_entity_id              TEXT NULL,
    saml_sso_url                TEXT NULL,
    saml_idp_certs              JSONB NULL, -- list of PEM X.509 certificates
    saml_sp_key_secret_ref      UUID NULL REFERENCES secrets(id) ON DELETE SET NULL,
    saml_nameid_format          VARCHAR(255) NULL,
    saml_attribute_mapping      JSONB NULL,
    -- Shared federation policy
    jit_enabled                 BOOLEAN NOT NULL DEFAULT TRUE,
    allow_email_linking         BOOLEAN NOT NULL DEFAULT TRUE,
    role_claim_mapping          JSONB NULL, -- explicit allow-list; NULL => member only
    clock_skew_seconds          INTEGER NOT NULL DEFAULT 60
                                  CHECK (clock_skew_seconds BETWEEN 0 AND 120),
    created_by                  UUID NULL REFERENCES users(id) ON DELETE SET NULL,
    updated_by                  UUID NULL REFERENCES users(id) ON DELETE SET NULL,
    created_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_identity_providers_tenant_name UNIQUE (tenant_id, name),
    CONSTRAINT ck_idp_oidc_required CHECK (
        protocol <> 'oidc' OR (issuer_url IS NOT NULL AND client_id IS NOT NULL)
    ),
    CONSTRAINT ck_idp_saml_required CHECK (
        protocol <> 'saml' OR (saml_entity_id IS NOT NULL AND saml_sso_url IS NOT NULL AND saml_idp_certs IS NOT NULL)
    )
);
CREATE INDEX ix_identity_providers_tenant ON identity_providers (tenant_id);

-- 4. External IdP subject <-> Lumen user bindings
CREATE TABLE user_identities (
    id                          UUID PRIMARY KEY,
    tenant_id                   UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_id                     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider_id                 UUID NOT NULL REFERENCES identity_providers(id) ON DELETE CASCADE,
    external_subject            VARCHAR(512) NOT NULL,
    external_email              VARCHAR(320) NULL,
    last_login_at               TIMESTAMPTZ NULL,
    created_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_user_identities_subject UNIQUE (tenant_id, provider_id, external_subject)
);
CREATE INDEX ix_user_identities_tenant_user ON user_identities (tenant_id, user_id);

-- 5. Per-tenant SCIM 2.0 bearer tokens (hashed only, never plaintext)
CREATE TABLE scim_tokens (
    id                          UUID PRIMARY KEY,
    tenant_id                   UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    name                        VARCHAR(120) NOT NULL,
    token_prefix                VARCHAR(24) NOT NULL,
    token_hash                  VARCHAR(64) NOT NULL UNIQUE,
    expires_at                  TIMESTAMPTZ NULL,
    revoked_at                  TIMESTAMPTZ NULL,
    last_used_at                TIMESTAMPTZ NULL,
    created_by                  UUID NULL REFERENCES users(id) ON DELETE SET NULL,
    revoked_by                  UUID NULL REFERENCES users(id) ON DELETE SET NULL,
    created_at                  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_scim_tokens_tenant ON scim_tokens (tenant_id);
```

#### Additive alterations to existing tables

- **`users`:**
  - `password_hash` becomes nullable with `CHECK (password_hash IS NOT NULL OR auth_source <> 'local')`;
  - `auth_source VARCHAR(20) NOT NULL DEFAULT 'local' CHECK (auth_source IN ('local', 'oidc', 'saml', 'scim'))`;
  - `is_active BOOLEAN NOT NULL DEFAULT TRUE`, `deprovisioned_at TIMESTAMPTZ NULL`, `token_version BIGINT NOT NULL DEFAULT 1`;
  - `is_break_glass BOOLEAN NOT NULL DEFAULT FALSE`;
  - `scim_external_id VARCHAR(512) NULL` with `UNIQUE (tenant_id, scim_external_id) WHERE scim_external_id IS NOT NULL`;
  - `email_attestation_source VARCHAR(24) NULL CHECK (email_attestation_source IS NULL OR email_attestation_source IN ('admin_manual', 'connector_oauth', 'idp_sso', 'scim'))`.
- **`refresh_tokens`:**
  - `family_id UUID NOT NULL` (backfilled to `id`), `INDEX (tenant_id, family_id)`;
  - `client_type VARCHAR(16) NOT NULL DEFAULT 'web' CHECK (client_type IN ('web', 'desktop'))`;
  - `device_id VARCHAR(128) NULL CHECK (client_type <> 'desktop' OR device_id IS NOT NULL)`;
  - `device_name VARCHAR(200) NULL`, `last_used_at TIMESTAMPTZ NULL`.
- **`groups` (`ADR-0022`):**
  - Widen `ck_groups_kind` to `kind IN ('user', 'system', 'external')`;
  - Add `external_provider_id UUID NULL REFERENCES identity_providers(id) ON DELETE SET NULL`, `external_id VARCHAR(512) NULL`, `external_email VARCHAR(320) NULL`, `external_synced_at TIMESTAMPTZ NULL`, `sync_stale BOOLEAN NOT NULL DEFAULT FALSE`;
  - Partial unique indexes: `(tenant_id, external_id) WHERE kind = 'external' AND external_id IS NOT NULL` and `(tenant_id, lower(external_email)) WHERE kind = 'external' AND external_email IS NOT NULL`.
- **`secrets` (CC-C vault):**
  - Widen `ck_secrets_kind` to `kind IN ('mcp_auth', 'search_api', 'connector_oauth', 'postgres_read', 'idp_oidc', 'idp_saml', 'other')`.

### 8. Wire Contract Sketch (Frozen per Child Feature via ADR-0006)

| Surface | Endpoints | Auth & Invariants |
|---|---|---|
| **SSO & Desktop Auth** | `POST /api/v1/auth/sso/discover` · `GET /api/v1/auth/sso/providers/{id}/start` · `GET /api/v1/auth/oidc/callback` · `POST /api/v1/auth/saml/{id}/acs` · `GET /api/v1/auth/saml/{id}/metadata` · `POST /api/v1/auth/desktop/exchange` · `POST /api/v1/auth/desktop/refresh` | Unauthenticated initiation; callbacks authenticated strictly by single-use Redis `state` / `InResponseTo` / `exchange_code` (`GETDEL`). |
| **Admin Identity** | `GET/PUT /api/v1/admin/identity/policy` · `GET/POST/DELETE /api/v1/admin/identity/domains` (+ `POST .../verify`) · `GET/POST/PUT/DELETE /api/v1/admin/identity/providers` (+ `POST .../test`) · `GET/POST/DELETE /api/v1/admin/identity/scim-tokens` · `PUT /api/v1/admin/members/{id}/break-glass` | Bearer JWT + `require_roles(Role.ADMIN)` (INV-5), tenant-scoped via `CurrentTenant` (INV-1), durable denials via `PermissionDeniedContext.run_guarded` (`#579`). |
| **SCIM 2.0** | `GET /scim/v2/{ServiceProviderConfig,Schemas,ResourceTypes}` · `GET/POST/PUT/PATCH/DELETE /scim/v2/Users` · `GET/POST/PUT/PATCH/DELETE /scim/v2/Groups` | Per-tenant SCIM bearer token only (`auth/scim_auth.py`), `application/scim+json`, cross-tenant IDs → `404`. |

### 9. Audit Event Taxonomy Additions (`INV-6`)

Additive to [spec 0004 §2.4](../specs/0004-security-and-domain-invariants.md) and `app.domain.audit.AuditAction` (updated in lockstep with `tests/test_audit_taxonomy.py` in each child issue). Deny-by-default is preserved — the taxonomy only grows, and **no token, client secret, authorization code, PKCE verifier, SAML raw assertion, or password ever enters `metadata`**.

| Action | Actor | Resource | Trigger & Safe Metadata |
|---|---|---|---|
| `auth.break_glass_login` | `user(admin_id)` | `session` | Local password login by a break-glass admin while `auth_mode='sso_enforced'`. Metadata: `{auth_method: "break_glass"}`. |
| `auth.session_revoked` | `user` or `system` | `session` | Forced revocation (SCIM deprovision, admin revoke, refresh-token reuse detection). Metadata: `{reason, revoked_count, family_id?}`. |
| `user.jit_provisioned` | `user(new_user_id)` | `user` | First verified SSO login creates a `member` account. Metadata: `{provider_id, protocol}`. |
| `user.identity_linked` | `user(user_id)` | `user` | Verified SSO identity linked to an existing tenant user. Metadata: `{provider_id, protocol}`. |
| `user.break_glass_updated` | `user(admin_id)` | `user` | Admin enables/disables `is_break_glass` on a tenant admin. Metadata: `{is_break_glass}`. |
| `idp.created` / `idp.updated` / `idp.deleted` / `idp.tested` | `user(admin_id)` | `identity_provider` | Admin OIDC/SAML IdP CRUD and discovery/metadata probe. Metadata: `{protocol, provider_vendor, enabled}` (never secret material). |
| `tenant.domain_added` / `tenant.domain_verified` / `tenant.domain_deleted` | `user(admin_id)` | `tenant_domain` | Corporate domain claim & DNS verification lifecycle. Metadata: `{domain, verification_method}`. |
| `tenant.auth_policy_updated` | `user(admin_id)` | `tenant` | Changes to `auth_mode`, `scim_enabled`, or break-glass limits. Metadata: `{auth_mode, scim_enabled}`. |
| `scim.token_created` / `scim.token_revoked` | `user(admin_id)` | `scim_token` | SCIM bearer token mint/revoke. Metadata: `{token_prefix, expires_at?}` (never raw token). |
| `scim.user_provisioned` / `scim.user_updated` / `scim.user_deprovisioned` | `system` *(with `source_origin=client`)* | `user` | SCIM 2.0 user create/update/deactivate. Metadata: `{scim_token_id, active}`. |
| `scim.group_synced` / `scim.group_deleted` | `system` *(with `source_origin=client`)* | `group` | SCIM 2.0 group create/update/membership-patch/delete (paired with `group.*` counts). Metadata: `{scim_token_id, added_count, removed_count}`. |

**SSO login & failure attribution (matching ADR-0019 §1):**
- Successful OIDC/SAML logins reuse `auth.login` with `metadata: {auth_method: "oidc"|"saml", provider_id}`.
- Callback failures whose consumed Redis `state` or `InResponseTo` resolves to a trusted `tenant_id` emit `auth.login_failed` (`outcome=denied|error`, `actor=anonymous`, `metadata: {provider_id, reason}`).
- Callbacks whose `state`/`InResponseTo` does **not** resolve have no trusted tenant and are logged to rate-limited ops telemetry (`structlog`) only — never fabricating a tenant-scoped audit row from untrusted input.
- Denied Admin Identity mutations emit durable `permission.denied` events through `PermissionDeniedContext.run_guarded` (`#579`).

### 10. Mandatory Negative-Test Matrix (`spec 0004` §3)

Every child issue (`#1111`, `#1112`, `#1113`) MUST ship its matching negative tests first (`AGENTS.md` §9):

| Invariant | Mandatory Fail-Closed Negative Cases |
|---|---|
| **INV-1 Tenancy** | Cross-tenant IdP / domain / SCIM token CRUD → **404** (never 403) · OIDC ID token with tenant B's `iss` presented to tenant A's provider → **401** · Google Workspace ID token with foreign `hd` or consumer `@gmail.com` → **401** · Entra ID token with foreign `tid` or `/common` issuer → **401** · Two tenants attempting to verify the same domain → second verification rejected (**409**) · Cross-tenant SCIM `GET/PUT/PATCH/DELETE /scim/v2/Users/{id}` or `/Groups/{id}` → **404** · RLS isolation test on Postgres (`0059_rls_sentinel`) proves zero rows leaked across `tenant_auth_policies`, `tenant_domains`, `identity_providers`, `user_identities`, `scim_tokens`. |
| **INV-2 Permission** | User deactivated via SCIM (`active=false` or `DELETE`) loses access to all group-granted and connector-ACL documents on the **very next request** · User removed from SCIM external group loses access to `group:<uuid>` mirrored connector documents immediately (parity-tested in **both** Postgres `_document_permitted` and OpenSearch `SearchAllowFilter`) · Unmapped external group or `sync_stale=true` group emits nothing in `map_acl` and excludes requester in `AllowSet` · Disabling `scim_enabled` excludes all `group:<uuid>` mirrored ACLs immediately · Same-tenant guest with non-verified email domain is excluded from `domain:<verified_domain>` connector shares · Manual Admin UI edit of `kind='external'` group membership → **409**. |
| **INV-4 Authn** | OIDC callback with missing/expired/replayed/forged `state` → **401**, zero outbound token exchange · OIDC ID token with `email_verified=false` or missing email → **401** · Wrong `aud`/`azp`, wrong `nonce`, expired `exp`, future `iat` beyond skew, `alg=none`/`HS256`, or unpinned JWK thumbprint → **401** · Desktop exchange with wrong PKCE `code_verifier`, wrong `redirect_uri`, replayed `code`, or non-loopback/unapproved `redirect_uri` → **401`/`422` · Desktop refresh with mismatched `device_id` or replayed rotated refresh token → **401** + **entire token family revoked** · SAML unsigned assertion, tampered signature, XML Signature Wrapping (dual/sibling assertion), XXE/DTD payload, `SHA-1` digest, wrong `Issuer`/`Audience`/`Recipient`, missing/unknown `InResponseTo`, expired `NotOnOrAfter`, or replayed `Assertion/@ID` → **401** · SCIM request with missing/expired/revoked SCIM token → **401** · SCIM token used on `/api/v1/*` or user JWT used on `/scim/v2/*` → **401** · Local password login by regular user when `auth_mode='sso_enforced'` → **401/403** · SSO login by deprovisioned (`is_active=false`) user → **401** (no silent reactivation) · Previously minted access JWT rejected with **401** immediately after SCIM deactivation (both Redis-up and Redis-down DB-fallback paths). |
| **INV-5 Authz** | Non-admin (`member`, `security`) calling any `/api/v1/admin/identity/*` or break-glass toggle endpoint → **403** + durable `permission.denied` · Non-admin cannot hold break-glass bypass (demoting a break-glass admin from `Role.ADMIN` immediately disables break-glass login) · JIT user created with no `role_claim_mapping` receives strictly `['member']` even if IdP sends `roles: ["admin"]`. |
| **INV-6 Audit** | Every SSO login, failed trusted-tenant callback, break-glass login, JIT provision, account link, IdP/domain/policy mutation, SCIM token create/revoke, SCIM user/group sync, and session revocation fails tests if its audit event is absent · `secret.accessed` emitted on OIDC client-secret / SAML key read · Serialization + grep tests prove zero client secrets, refresh/SCIM tokens, authorization codes, PKCE verifiers, or raw SAML assertions appear in audit metadata, logs, or API responses. |
| **INV-8 Input/State** | Malformed OIDC/SAML config, private-IP discovery URL (SSRF), or `clock_skew_seconds > 120` → **422** · Enabling `sso_enforced` without an enabled IdP and ≥ 1 active break-glass admin → **409** · SCIM attempting to deactivate the last break-glass admin under `sso_enforced` → **409**. |

## Consequences

- **Closes CC-3 enterprise federation (`spec 0004 §2.3`):** Tenants can adopt Keycloak, Okta, Microsoft Entra ID, or Google Workspace over OIDC 1.0 or SAML 2.0 while local password auth remains supported for development, self-hosted SMBs, and audited break-glass recovery.
- **Unblocks mirrored connector group ACLs (`ADR-0019` + `ADR-0022`):** SCIM 2.0 populates `groups (kind='external')` and `group_members`, which widen `AllowSet.acl_principals` with `group:<lumen_group_uuid>` and `domain:<verified_domain>`. Google Drive, M365, Slack, and Confluence group permissions enforce through the single existing `INV-2` chokepoint with zero OpenSearch mapping changes and zero re-indexing on membership changes.
- **Immediate offboarding:** Combining `token_version` + Redis revocation watermark (with DB fallback) + refresh-token revocation + `group_members` deletion + WebSocket disconnect closes both the session and retrieval windows immediately upon SCIM deactivation.
- **Native desktop readiness:** The double-PKCE backend-brokered flow + device-bound rotating refresh tokens support Electron/Tauri desktop apps uniformly across OIDC and SAML without exposing tokens in redirect URLs or WebViews.
- **Operational & dependency costs:**
  - SAML 2.0 introduces a vetted XML signature library (`signxml` + `lxml`/`defusedxml` with DTD/XXE disabled) quarantined strictly inside `backend/app/auth/saml.py`;
  - Enabling `sso_enforced` requires DNS domain verification and break-glass admin discipline;
  - The revocation fast-path adds one Redis lookup per authenticated request (microsecond-range, with indexed Postgres fallback on Redis unavailability).
- **Delivery sequence (`ADR-0006` contract-first):**
  1. **This ADR (`#1110`):** Serialized architecture seam (complete).
  2. **[#1111](https://github.com/k-sandhu/lumen-copilot/issues/1111) (CC — OIDC SSO & Core Identity Foundation):** Migrations for `tenant_auth_policies`, `tenant_domains`, `identity_providers`, `user_identities`, `users`/`refresh_tokens`/`secrets` additions; `auth/oidc.py`, `auth/jwks.py`, `auth/state.py`, `auth/revocation.py`; JIT, linking, break-glass, Desktop PKCE exchange/refresh; Keycloak local Compose `--profile sso`; login UI SSO redirect.
  3. **[#1112](https://github.com/k-sandhu/lumen-copilot/issues/1112) (Feature — SCIM 2.0 & Connector Group ACL Expansion):** `scim_tokens` + `groups` external columns migration; `auth/scim_auth.py` + `scim_service.py` + `/scim/v2/{Users,Groups}`; immediate deprovisioning revocation; `AllowSet.acl_principals` + `AclMappingContext` external group & verified domain expansion (unblocking Google Drive + future M365/Slack/Confluence group ACLs).
  4. **[#1113](https://github.com/k-sandhu/lumen-copilot/issues/1113) (Feature — SAML 2.0 & Admin Identity UI):** `auth/saml.py` SP-initiated SAML 2.0 + ACS/metadata endpoints; Admin Identity Console UI (OIDC/SAML setup, domain verification, SCIM token rotation, auth mode & break-glass management).
