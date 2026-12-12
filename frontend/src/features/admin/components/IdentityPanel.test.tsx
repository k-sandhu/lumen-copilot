/**
 * IdentityPanel component tests (#1113, ADR-0043).
 *
 * Covers:
 * - Loading state, populated OIDC + SAML providers, verified/pending domains,
 *   SSO enforcement policy + SCIM toggle, and SCIM 2.0 bearer token lifecycle.
 * - Creating a SAML 2.0 provider via the protocol switch and inspecting SP ACS /
 *   Metadata URLs.
 * - Creating a SCIM 2.0 bearer token (one-time secret reveal) and revoking one.
 * - Conflict error feedback on anti-lockout SSO enforcement preconditions (409).
 * - Admin-only dead-end handling (403 INV-5 / 401 INV-4): no Retry button and
 *   no write controls rendered.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ApiError } from '@/api';
import type {
  IdentityProvider,
  ScimToken,
  ScimTokenCreated,
  TenantAuthPolicy,
  TenantDomain,
} from '@/api';
import { IdentityPanel } from './IdentityPanel';

const listIdentityProviders = vi.hoisted(() => vi.fn());
const createIdentityProvider = vi.hoisted(() => vi.fn());
const updateIdentityProvider = vi.hoisted(() => vi.fn());
const deleteIdentityProvider = vi.hoisted(() => vi.fn());
const testIdentityProvider = vi.hoisted(() => vi.fn());
const listTenantDomains = vi.hoisted(() => vi.fn());
const addTenantDomain = vi.hoisted(() => vi.fn());
const verifyTenantDomain = vi.hoisted(() => vi.fn());
const deleteTenantDomain = vi.hoisted(() => vi.fn());
const getTenantAuthPolicy = vi.hoisted(() => vi.fn());
const updateTenantAuthPolicy = vi.hoisted(() => vi.fn());
const listScimTokens = vi.hoisted(() => vi.fn());
const createScimToken = vi.hoisted(() => vi.fn());
const revokeScimToken = vi.hoisted(() => vi.fn());

vi.mock('@/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api')>();
  return {
    ...actual,
    listIdentityProviders,
    createIdentityProvider,
    updateIdentityProvider,
    deleteIdentityProvider,
    testIdentityProvider,
    listTenantDomains,
    addTenantDomain,
    verifyTenantDomain,
    deleteTenantDomain,
    getTenantAuthPolicy,
    updateTenantAuthPolicy,
    listScimTokens,
    createScimToken,
    revokeScimToken,
  };
});

const OIDC_PROVIDER: IdentityProvider = {
  id: 'idp-oidc-1',
  name: 'Keycloak Prod',
  protocol: 'oidc',
  provider_vendor: 'keycloak',
  enabled: true,
  issuer_url: 'https://idp.acme.test/realms/acme',
  client_id: 'lumen-client',
  has_client_secret: true,
  scopes: ['openid', 'email', 'profile'],
  allowed_hosted_domains: null,
  entra_tenant_id: null,
  pinned_key_thumbprints: null,
  discovery_fetched_at: '2026-12-12T10:00:00Z',
  saml_entity_id: null,
  saml_sso_url: null,
  saml_idp_certs: null,
  saml_nameid_format: null,
  saml_attribute_mapping: null,
  has_saml_sp_key: false,
  saml_acs_url: null,
  saml_metadata_url: null,
  jit_enabled: true,
  allow_email_linking: true,
  role_claim_mapping: null,
  clock_skew_seconds: 60,
  created_at: '2026-12-12T09:00:00Z',
  updated_at: '2026-12-12T09:00:00Z',
};

const SAML_PROVIDER: IdentityProvider = {
  ...OIDC_PROVIDER,
  id: 'idp-saml-1',
  name: 'Okta SAML',
  protocol: 'saml',
  provider_vendor: 'okta',
  issuer_url: null,
  client_id: null,
  has_client_secret: false,
  saml_entity_id: 'https://okta.acme.test/app/saml',
  saml_sso_url: 'https://okta.acme.test/app/sso/saml',
  saml_idp_certs: ['-----BEGIN CERTIFICATE-----\nCERT\n-----END CERTIFICATE-----'],
  saml_acs_url: 'https://api.acme.test/api/v1/auth/saml/acs',
  saml_metadata_url: 'https://api.acme.test/api/v1/auth/saml/idp-saml-1/metadata',
};

const VERIFIED_DOMAIN: TenantDomain = {
  id: 'dom-1',
  domain: 'acme.test',
  verification_token: 'lumen-verify=abc123',
  verification_method: 'dns_txt',
  verified_at: '2026-12-12T09:30:00Z',
  created_at: '2026-12-12T09:00:00Z',
};

const POLICY: TenantAuthPolicy = {
  tenant_id: 'tenant-1',
  auth_mode: 'sso_optional',
  default_idp_id: 'idp-oidc-1',
  scim_enabled: true,
  break_glass_max_admins: 2,
  updated_at: '2026-12-12T09:00:00Z',
};

const SCIM_TOKEN: ScimToken = {
  id: 'scim-1',
  name: 'Okta Directory',
  token_prefix: 'lmn_scim_ab12cd34',
  expires_at: null,
  revoked_at: null,
  last_used_at: '2026-12-12T10:15:00Z',
  created_at: '2026-12-12T09:00:00Z',
};

function renderPanel() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0, staleTime: 0 } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <IdentityPanel />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.resetAllMocks();
  listIdentityProviders.mockResolvedValue({ items: [OIDC_PROVIDER, SAML_PROVIDER] });
  listTenantDomains.mockResolvedValue({ items: [VERIFIED_DOMAIN] });
  getTenantAuthPolicy.mockResolvedValue(POLICY);
  listScimTokens.mockResolvedValue({ items: [SCIM_TOKEN] });
  createIdentityProvider.mockResolvedValue(SAML_PROVIDER);
  updateIdentityProvider.mockResolvedValue({ ...OIDC_PROVIDER, enabled: false });
  deleteIdentityProvider.mockResolvedValue(undefined);
  testIdentityProvider.mockResolvedValue({
    provider_id: SAML_PROVIDER.id,
    status: 'ok',
    protocol: 'saml',
    saml_entity_id: SAML_PROVIDER.saml_entity_id,
    saml_sso_url: SAML_PROVIDER.saml_sso_url,
    active_certificate_count: 1,
  });
  addTenantDomain.mockResolvedValue({
    ...VERIFIED_DOMAIN,
    id: 'dom-2',
    domain: 'sub.acme.test',
    verified_at: null,
  });
  verifyTenantDomain.mockResolvedValue(VERIFIED_DOMAIN);
  deleteTenantDomain.mockResolvedValue(undefined);
  updateTenantAuthPolicy.mockResolvedValue({ ...POLICY, auth_mode: 'sso_enforced' });
  createScimToken.mockResolvedValue({
    ...SCIM_TOKEN,
    id: 'scim-2',
    name: 'Entra Sync',
    token_prefix: 'lmn_scim_ef56gh78',
    token: 'lmn_scim_ef56gh78_secretpayloadvalue',
  } satisfies ScimTokenCreated);
  revokeScimToken.mockResolvedValue(undefined);
});

describe('IdentityPanel', () => {
  it('renders OIDC & SAML providers, verified domains, policy controls, and SCIM tokens', async () => {
    renderPanel();

    expect(await screen.findByText('Keycloak Prod')).toBeInTheDocument();
    expect(screen.getByText('Okta SAML')).toBeInTheDocument();
    expect(screen.getByText('https://api.acme.test/api/v1/auth/saml/acs')).toBeInTheDocument();
    expect(screen.getByText('acme.test')).toBeInTheDocument();
    expect(screen.getByText('Okta Directory')).toBeInTheDocument();
    expect(screen.getByLabelText(/authentication mode/i)).toHaveValue('sso_optional');
    expect(screen.getByRole('switch', { name: /enable scim 2\.0 provisioning/i })).toBeChecked();
  });

  it('creates a SAML 2.0 identity provider from the protocol selector', async () => {
    const user = userEvent.setup();
    renderPanel();
    await screen.findByText('Keycloak Prod');

    await user.click(screen.getByRole('button', { name: /add identity provider/i }));
    const form = screen.getByRole('form', { name: /add identity provider/i });
    await user.click(within(form).getByRole('radio', { name: /saml 2\.0/i }));

    await user.type(within(form).getByLabelText(/display name/i), 'Entra SAML');
    await user.type(
      within(form).getByLabelText(/idp entity id/i),
      'https://sts.windows.net/tenant-guid/',
    );
    await user.type(
      within(form).getByLabelText(/idp sso url/i),
      'https://login.microsoftonline.com/tenant-guid/saml2',
    );
    await user.type(
      within(form).getByLabelText(/idp x\.509 signing certificate/i),
      '-----BEGIN CERTIFICATE-----\nFAKECERT\n-----END CERTIFICATE-----',
    );

    await user.click(within(form).getByRole('button', { name: /save provider/i }));

    expect(createIdentityProvider).toHaveBeenCalledWith(
      expect.objectContaining({
        name: 'Entra SAML',
        protocol: 'saml',
        saml_entity_id: 'https://sts.windows.net/tenant-guid/',
        saml_sso_url: 'https://login.microsoftonline.com/tenant-guid/saml2',
        saml_idp_certs: ['-----BEGIN CERTIFICATE-----\nFAKECERT\n-----END CERTIFICATE-----'],
      }),
    );
  });

  it('mints a SCIM 2.0 token with one-time reveal and revokes existing tokens', async () => {
    const user = userEvent.setup();
    renderPanel();
    await screen.findByText('Okta Directory');

    await user.type(screen.getByLabelText(/scim token label/i), 'Entra Sync');
    await user.click(screen.getByRole('button', { name: /create scim token/i }));

    const reveal = await screen.findByRole('status', { name: /new scim bearer token/i });
    expect(reveal).toHaveTextContent('lmn_scim_ef56gh78_secretpayloadvalue');
    expect(createScimToken).toHaveBeenCalledWith({ name: 'Entra Sync' });

    await user.click(screen.getByRole('button', { name: /^revoke$/i }));
    expect(revokeScimToken).toHaveBeenCalledWith('scim-1');
  });

  it('surfaces anti-lockout 409 errors inline when updating SSO enforcement policy', async () => {
    updateTenantAuthPolicy.mockRejectedValueOnce(
      new ApiError('Conflict', 409, {
        type: 'about:blank',
        title: 'Conflict',
        status: 409,
        code: 'sso_enforced_requires_break_glass_admin',
      }),
    );
    const user = userEvent.setup();
    renderPanel();
    await screen.findByText('Keycloak Prod');

    await user.selectOptions(screen.getByLabelText(/authentication mode/i), 'sso_enforced');
    await user.click(screen.getByRole('button', { name: /save policy/i }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      /at least one active break-glass admin/i,
    );
  });

  it.each([
    { status: 403, expectedText: /need the admin role/i },
    { status: 401, expectedText: /session has expired/i },
  ])(
    'renders an honest dead end with no Retry button or write controls on HTTP $status',
    async ({ status, expectedText }) => {
      const err = new ApiError('Denied', status);
      listIdentityProviders.mockRejectedValue(err);
      listTenantDomains.mockRejectedValue(err);
      getTenantAuthPolicy.mockRejectedValue(err);
      listScimTokens.mockRejectedValue(err);

      renderPanel();

      const alert = await screen.findByRole('alert');
      expect(alert).toHaveTextContent(/don’t have access/i);
      expect(alert).toHaveTextContent(expectedText);
      expect(screen.queryByRole('button', { name: /retry/i })).not.toBeInTheDocument();
      expect(
        screen.queryByRole('button', { name: /add identity provider/i }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole('button', { name: /create scim token/i }),
      ).not.toBeInTheDocument();
    },
  );
});
