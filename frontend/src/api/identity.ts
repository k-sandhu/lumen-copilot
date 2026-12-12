/**
 * Enterprise Identity admin API client — OIDC / SAML 2.0 providers, verified
 * tenant domains, SSO enforcement policy, break-glass admin status, and SCIM
 * 2.0 bearer tokens (ADR-0043, #1111/#1112/#1113).
 *
 * Strictly behind `frontend/src/api/` (ADR-0004): UI features consume typed
 * hooks wrapping these functions and never call `fetch` directly.
 */
import { request } from './client';
import type {
  BreakGlassStatus,
  IdentityProvider,
  IdentityProviderCreate,
  IdentityProviderList,
  IdentityProviderTestResult,
  IdentityProviderUpdate,
  ScimToken,
  ScimTokenCreate,
  ScimTokenCreated,
  ScimTokenList,
  TenantAuthPolicy,
  TenantAuthPolicyUpdate,
  TenantDomain,
  TenantDomainCreate,
  TenantDomainList,
  TenantDomainVerifyRequest,
} from './types';

// --- Identity providers (OIDC & SAML 2.0) -----------------------------------

export function listIdentityProviders(signal?: AbortSignal): Promise<IdentityProviderList> {
  return request<IdentityProviderList>('/admin/identity/providers', { method: 'GET', signal });
}

export function createIdentityProvider(
  body: IdentityProviderCreate,
  signal?: AbortSignal,
): Promise<IdentityProvider> {
  return request<IdentityProvider>('/admin/identity/providers', {
    method: 'POST',
    json: body,
    signal,
  });
}

export function updateIdentityProvider(
  providerId: string,
  body: IdentityProviderUpdate,
  signal?: AbortSignal,
): Promise<IdentityProvider> {
  return request<IdentityProvider>(`/admin/identity/providers/${encodeURIComponent(providerId)}`, {
    method: 'PUT',
    json: body,
    signal,
  });
}

export function deleteIdentityProvider(providerId: string, signal?: AbortSignal): Promise<void> {
  return request<void>(`/admin/identity/providers/${encodeURIComponent(providerId)}`, {
    method: 'DELETE',
    signal,
  });
}

export function testIdentityProvider(
  providerId: string,
  signal?: AbortSignal,
): Promise<IdentityProviderTestResult> {
  return request<IdentityProviderTestResult>(
    `/admin/identity/providers/${encodeURIComponent(providerId)}/test`,
    { method: 'POST', signal },
  );
}

// --- Verified tenant domains ------------------------------------------------

export function listTenantDomains(signal?: AbortSignal): Promise<TenantDomainList> {
  return request<TenantDomainList>('/admin/identity/domains', { method: 'GET', signal });
}

export function addTenantDomain(
  body: TenantDomainCreate,
  signal?: AbortSignal,
): Promise<TenantDomain> {
  return request<TenantDomain>('/admin/identity/domains', {
    method: 'POST',
    json: body,
    signal,
  });
}

export function verifyTenantDomain(
  domainId: string,
  body?: TenantDomainVerifyRequest,
  signal?: AbortSignal,
): Promise<TenantDomain> {
  return request<TenantDomain>(
    `/admin/identity/domains/${encodeURIComponent(domainId)}/verify`,
    {
      method: 'POST',
      json: body ?? { verification_method: 'operator_bootstrap' },
      signal,
    },
  );
}

export function deleteTenantDomain(domainId: string, signal?: AbortSignal): Promise<void> {
  return request<void>(`/admin/identity/domains/${encodeURIComponent(domainId)}`, {
    method: 'DELETE',
    signal,
  });
}

// --- Tenant auth policy & break-glass admins --------------------------------

export function getTenantAuthPolicy(signal?: AbortSignal): Promise<TenantAuthPolicy> {
  return request<TenantAuthPolicy>('/admin/identity/policy', { method: 'GET', signal });
}

export function updateTenantAuthPolicy(
  body: TenantAuthPolicyUpdate,
  signal?: AbortSignal,
): Promise<TenantAuthPolicy> {
  return request<TenantAuthPolicy>('/admin/identity/policy', {
    method: 'PUT',
    json: body,
    signal,
  });
}

export function setMemberBreakGlass(
  memberId: string,
  isBreakGlass: boolean,
  signal?: AbortSignal,
): Promise<BreakGlassStatus> {
  return request<BreakGlassStatus>(
    `/admin/members/${encodeURIComponent(memberId)}/break-glass`,
    {
      method: 'PUT',
      json: { is_break_glass: isBreakGlass },
      signal,
    },
  );
}

// --- SCIM 2.0 bearer tokens -------------------------------------------------

export function listScimTokens(signal?: AbortSignal): Promise<ScimTokenList> {
  return request<ScimTokenList>('/admin/scim-tokens', { method: 'GET', signal });
}

export function createScimToken(
  body: ScimTokenCreate,
  signal?: AbortSignal,
): Promise<ScimTokenCreated> {
  return request<ScimTokenCreated>('/admin/scim-tokens', {
    method: 'POST',
    json: body,
    signal,
  });
}

export function getScimToken(tokenId: string, signal?: AbortSignal): Promise<ScimToken> {
  return request<ScimToken>(`/admin/scim-tokens/${encodeURIComponent(tokenId)}`, {
    method: 'GET',
    signal,
  });
}

export function revokeScimToken(tokenId: string, signal?: AbortSignal): Promise<void> {
  return request<void>(`/admin/scim-tokens/${encodeURIComponent(tokenId)}`, {
    method: 'DELETE',
    signal,
  });
}
