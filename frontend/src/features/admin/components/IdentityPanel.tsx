/**
 * IdentityPanel — Admin Enterprise Identity & Federation console (ADR-0043, #1113).
 *
 * Craft-first Operate surface (#1145): single 1px hairline elevation, zero
 * eyebrows or glows, and `deadEndStatuses={[401, 403]}` so non-admins (INV-5)
 * or expired sessions (INV-4) see an honest access explanation with no retry
 * loop and no write controls.
 *
 * Four focused sections:
 *   1. SSO & Provisioning Policy (`local_only` / `sso_optional` / `sso_enforced`,
 *      default IdP, SCIM 2.0 toggle, break-glass admin cap).
 *   2. Identity Providers — OIDC 1.0 and SAML 2.0 configuration, metadata XML
 *      import, certificate management, enable/disable toggle, and validation probe.
 *   3. Verified Tenant Domains — claim corporate domains, inspect DNS TXT tokens,
 *      verify ownership, and remove domains.
 *   4. SCIM 2.0 Directory Tokens — mint bearer tokens (shown once at creation)
 *      and revoke active tokens.
 */
import { useEffect, useId, useState } from 'react';
import { ApiError } from '@/api';
import type {
  IdentityProvider,
  IdentityProviderCreate,
  IdentityProviderProtocol,
  IdentityProviderVendor,
  ScimTokenCreated,
  TenantAuthMode,
} from '@/api';
import { StatusDot } from '@/ui';
import { ADMIN_PANEL_CAPABILITIES } from '../model/panelCapabilities';
import {
  useAddTenantDomain,
  useCreateIdentityProvider,
  useCreateScimToken,
  useDeleteIdentityProvider,
  useDeleteTenantDomain,
  useIdentityProviders,
  useRevokeScimToken,
  useScimTokens,
  useTenantAuthPolicy,
  useTenantDomains,
  useTestIdentityProvider,
  useUpdateIdentityProvider,
  useUpdateTenantAuthPolicy,
  useVerifyTenantDomain,
} from '../model/queries';
import { PanelBody, PanelCapabilityBadge, PanelEmpty } from './PanelState';

const READ_DEAD_ENDS = [401, 403];

const OIDC_VENDORS: Array<{ value: IdentityProviderVendor; label: string }> = [
  { value: 'keycloak', label: 'Keycloak' },
  { value: 'okta', label: 'Okta' },
  { value: 'entra', label: 'Microsoft Entra ID' },
  { value: 'google_workspace', label: 'Google Workspace' },
  { value: 'generic_oidc', label: 'Generic OIDC' },
];

const SAML_VENDORS: Array<{ value: IdentityProviderVendor; label: string }> = [
  { value: 'generic_saml', label: 'Generic SAML 2.0' },
  { value: 'okta', label: 'Okta' },
  { value: 'entra', label: 'Microsoft Entra ID' },
  { value: 'keycloak', label: 'Keycloak' },
  { value: 'google_workspace', label: 'Google Workspace' },
];

const VENDOR_LABELS: Record<IdentityProviderVendor, string> = {
  keycloak: 'Keycloak',
  okta: 'Okta',
  entra: 'Microsoft Entra ID',
  google_workspace: 'Google Workspace',
  generic_oidc: 'Generic OIDC',
  generic_saml: 'Generic SAML 2.0',
};

const AUTH_MODE_OPTIONS: Array<{ value: TenantAuthMode; label: string; help: string }> = [
  {
    value: 'local_only',
    label: 'Local passwords only',
    help: 'Users authenticate with Lumen email and password.',
  },
  {
    value: 'sso_optional',
    label: 'SSO optional',
    help: 'Users may sign in via configured OIDC/SAML IdPs or local password.',
  },
  {
    value: 'sso_enforced',
    label: 'SSO enforced',
    help: 'Requires corporate SSO for all users except designated break-glass admins.',
  },
];

interface Notice {
  kind: 'ok' | 'error';
  message: string;
}

function isDeadEndError(error: unknown): boolean {
  return error instanceof ApiError && READ_DEAD_ENDS.includes(error.status);
}

function describeIdentityError(error: unknown, fallback: string): string {
  if (error instanceof ApiError) {
    if (error.status === 403) return 'You need the admin role to manage identity settings.';
    if (error.status === 401) return 'Your session has expired. Sign in again.';
    if (error.status === 404) return 'That identity resource no longer exists.';
    const code = error.problem?.code;
    if (code === 'sso_enforced_requires_idp') {
      return 'Enable at least one identity provider before enforcing SSO.';
    }
    if (code === 'sso_enforced_requires_break_glass_admin') {
      return 'Designate at least one active break-glass admin with a local password before enforcing SSO.';
    }
    if (code === 'last_enabled_idp') {
      return 'Cannot disable or delete the last enabled identity provider while SSO is enforced.';
    }
    if (code === 'domain_verified_elsewhere') {
      return 'That domain is already verified by another tenant.';
    }
    if (code === 'domain_exists') {
      return 'That domain is already claimed by this tenant.';
    }
    if (code === 'identity_provider_name_exists') {
      return 'An identity provider with that name already exists.';
    }
    if (code === 'scim_token_limit_reached') {
      return 'Maximum of 2 active SCIM tokens reached. Revoke an existing token before creating another.';
    }
    return error.displayMessage || fallback;
  }
  if (error instanceof Error && error.message) return error.message;
  return fallback;
}

function splitPemCertificates(raw: string): string[] {
  const matches = raw.match(/-----BEGIN CERTIFICATE-----[\s\S]*?-----END CERTIFICATE-----/g);
  if (matches && matches.length > 0) {
    return matches.map((block) => block.trim());
  }
  const trimmed = raw.trim();
  return trimmed ? [trimmed] : [];
}

function formatDate(iso: string | null): string {
  if (!iso) return 'Never';
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  return new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(
    parsed,
  );
}

function copyText(text: string): Promise<void> {
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    return navigator.clipboard.writeText(text);
  }
  return Promise.resolve();
}

function ProviderRow({
  provider,
  busy,
  testing,
  onToggleEnabled,
  onTest,
  onDelete,
  onCopied,
}: {
  provider: IdentityProvider;
  busy: boolean;
  testing: boolean;
  onToggleEnabled: () => void;
  onTest: () => void;
  onDelete: () => void;
  onCopied: (label: string) => void;
}) {
  const isSaml = provider.protocol === 'saml';
  const endpointSummary = isSaml
    ? (provider.saml_entity_id ?? provider.saml_sso_url ?? 'SAML 2.0')
    : (provider.issuer_url ?? 'OIDC 1.0');

  return (
    <div className="flex flex-col gap-3 px-5 py-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-medium text-foreground">{provider.name}</span>
            <span className="rounded-[var(--r-sm)] border border-border bg-surface-muted px-1.5 py-0.5 font-mono text-[11px] font-medium uppercase text-foreground-muted">
              {isSaml ? 'SAML 2.0' : 'OIDC'}
            </span>
            <span className="text-xs text-foreground-muted">
              {VENDOR_LABELS[provider.provider_vendor] ?? provider.provider_vendor}
            </span>
            <StatusDot
              tone={provider.enabled ? 'ok' : 'muted'}
              label={provider.enabled ? 'Enabled' : 'Disabled'}
            />
          </div>
          <p className="truncate font-mono text-xs text-foreground-muted">{endpointSummary}</p>
          <div className="flex flex-wrap gap-3 text-xs text-foreground-muted">
            <span>JIT: {provider.jit_enabled ? 'On' : 'Off'}</span>
            <span>Email linking: {provider.allow_email_linking ? 'On' : 'Off'}</span>
            {isSaml ? (
              <span>Certs: {provider.saml_idp_certs?.length ?? 0}</span>
            ) : (
              <span>
                Client secret: {provider.has_client_secret ? 'Stored in vault' : 'Public'}
              </span>
            )}
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <label className="inline-flex cursor-pointer items-center gap-2">
            <input
              type="checkbox"
              role="switch"
              checked={provider.enabled}
              disabled={busy}
              aria-label={`Enable ${provider.name}`}
              onChange={onToggleEnabled}
              className="lc-switch"
            />
            <span className="text-xs text-foreground-muted">
              {provider.enabled ? 'Enabled' : 'Disabled'}
            </span>
          </label>
          <button
            type="button"
            disabled={busy || testing}
            onClick={onTest}
            className="lc-btn-secondary !min-h-[28px] !px-2.5 !text-xs"
          >
            {testing ? 'Testing…' : 'Test'}
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={onDelete}
            className="lc-btn-secondary !min-h-[28px] !px-2.5 !text-xs text-danger"
          >
            Delete
          </button>
        </div>
      </div>

      {isSaml && (provider.saml_acs_url || provider.saml_metadata_url) ? (
        <div className="grid gap-2 rounded-[var(--r-md)] border border-border bg-surface-muted/40 p-3 text-xs sm:grid-cols-2">
          {provider.saml_acs_url ? (
            <div className="min-w-0">
              <div className="flex items-center justify-between gap-2">
                <span className="font-medium text-foreground-muted">SP ACS URL</span>
                <button
                  type="button"
                  onClick={() => {
                    void copyText(provider.saml_acs_url ?? '');
                    onCopied('SP ACS URL');
                  }}
                  className="text-xs text-accent hover:underline"
                >
                  Copy
                </button>
              </div>
              <p className="mt-0.5 truncate font-mono text-foreground">{provider.saml_acs_url}</p>
            </div>
          ) : null}
          {provider.saml_metadata_url ? (
            <div className="min-w-0">
              <div className="flex items-center justify-between gap-2">
                <span className="font-medium text-foreground-muted">SP Entity ID / Metadata</span>
                <button
                  type="button"
                  onClick={() => {
                    void copyText(provider.saml_metadata_url ?? '');
                    onCopied('SP Metadata URL');
                  }}
                  className="text-xs text-accent hover:underline"
                >
                  Copy
                </button>
              </div>
              <p className="mt-0.5 truncate font-mono text-foreground">
                {provider.saml_metadata_url}
              </p>
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

export function IdentityPanel() {
  const idPrefix = useId();
  const providersQuery = useIdentityProviders();
  const domainsQuery = useTenantDomains();
  const policyQuery = useTenantAuthPolicy();
  const scimTokensQuery = useScimTokens();

  const createProvider = useCreateIdentityProvider();
  const updateProvider = useUpdateIdentityProvider();
  const deleteProvider = useDeleteIdentityProvider();
  const testProvider = useTestIdentityProvider();
  const addDomain = useAddTenantDomain();
  const verifyDomain = useVerifyTenantDomain();
  const deleteDomain = useDeleteTenantDomain();
  const updatePolicy = useUpdateTenantAuthPolicy();
  const createScim = useCreateScimToken();
  const revokeScim = useRevokeScimToken();

  const [notice, setNotice] = useState<Notice | null>(null);

  // Policy draft state
  const [authMode, setAuthMode] = useState<TenantAuthMode>('local_only');
  const [defaultIdpId, setDefaultIdpId] = useState<string>('');
  const [scimEnabled, setScimEnabled] = useState(false);
  const [breakGlassMax, setBreakGlassMax] = useState(2);

  useEffect(() => {
    if (!policyQuery.data) return;
    setAuthMode(policyQuery.data.auth_mode);
    setDefaultIdpId(policyQuery.data.default_idp_id ?? '');
    setScimEnabled(policyQuery.data.scim_enabled);
    setBreakGlassMax(policyQuery.data.break_glass_max_admins);
  }, [policyQuery.data]);

  // Add Identity Provider form state
  const [showAddProvider, setShowAddProvider] = useState(false);
  const [protocol, setProtocol] = useState<IdentityProviderProtocol>('oidc');
  const [providerName, setProviderName] = useState('');
  const [vendor, setVendor] = useState<IdentityProviderVendor>('keycloak');
  const [issuerUrl, setIssuerUrl] = useState('');
  const [clientId, setClientId] = useState('');
  const [clientSecret, setClientSecret] = useState('');
  const [entraTenantId, setEntraTenantId] = useState('');
  const [hostedDomains, setHostedDomains] = useState('');
  const [samlEntityId, setSamlEntityId] = useState('');
  const [samlSsoUrl, setSamlSsoUrl] = useState('');
  const [samlCertPem, setSamlCertPem] = useState('');
  const [samlMetadataXml, setSamlMetadataXml] = useState('');
  const [jitEnabled, setJitEnabled] = useState(true);
  const [allowEmailLinking, setAllowEmailLinking] = useState(true);
  const [providerEnabled, setProviderEnabled] = useState(true);

  // Domain add form state
  const [domainInput, setDomainInput] = useState('');

  // SCIM token create form + one-time reveal state
  const [scimTokenName, setScimTokenName] = useState('');
  const [createdScimToken, setCreatedScimToken] = useState<ScimTokenCreated | null>(null);

  const primaryLoading =
    providersQuery.isLoading ||
    domainsQuery.isLoading ||
    policyQuery.isLoading ||
    scimTokensQuery.isLoading;

  const primaryError =
    providersQuery.error ?? domainsQuery.error ?? policyQuery.error ?? scimTokensQuery.error;

  const deadEnd = isDeadEndError(primaryError);

  const refetchAll = () => {
    void providersQuery.refetch();
    void domainsQuery.refetch();
    void policyQuery.refetch();
    void scimTokensQuery.refetch();
  };

  const handleProtocolChange = (next: IdentityProviderProtocol) => {
    setProtocol(next);
    setVendor(next === 'saml' ? 'generic_saml' : 'keycloak');
  };

  const resetProviderForm = () => {
    setProviderName('');
    setIssuerUrl('');
    setClientId('');
    setClientSecret('');
    setEntraTenantId('');
    setHostedDomains('');
    setSamlEntityId('');
    setSamlSsoUrl('');
    setSamlCertPem('');
    setSamlMetadataXml('');
    setJitEnabled(true);
    setAllowEmailLinking(true);
    setProviderEnabled(true);
  };

  const handleSavePolicy = async (event: React.FormEvent) => {
    event.preventDefault();
    setNotice(null);
    try {
      await updatePolicy.mutateAsync({
        auth_mode: authMode,
        default_idp_id: defaultIdpId || null,
        scim_enabled: scimEnabled,
        break_glass_max_admins: breakGlassMax,
      });
      setNotice({ kind: 'ok', message: 'Authentication and provisioning policy saved.' });
    } catch (err) {
      setNotice({
        kind: 'error',
        message: describeIdentityError(err, 'Could not update authentication policy.'),
      });
    }
  };

  const handleCreateProvider = async (event: React.FormEvent) => {
    event.preventDefault();
    setNotice(null);
    const trimmedName = providerName.trim();
    if (!trimmedName) {
      setNotice({ kind: 'error', message: 'Provider name is required.' });
      return;
    }

    let payload: IdentityProviderCreate;
    if (protocol === 'saml') {
      const certs = splitPemCertificates(samlCertPem);
      const xml = samlMetadataXml.trim();
      if (!xml && (!samlEntityId.trim() || !samlSsoUrl.trim() || certs.length === 0)) {
        setNotice({
          kind: 'error',
          message:
            'Provide IdP Metadata XML or fill in IdP Entity ID, SSO URL, and at least one X.509 certificate.',
        });
        return;
      }
      payload = {
        name: trimmedName,
        protocol: 'saml',
        provider_vendor: vendor,
        saml_entity_id: samlEntityId.trim() || null,
        saml_sso_url: samlSsoUrl.trim() || null,
        saml_idp_certs: certs.length > 0 ? certs : null,
        saml_metadata_xml: xml || null,
        jit_enabled: jitEnabled,
        allow_email_linking: allowEmailLinking,
        enabled: providerEnabled,
      };
    } else {
      if (!issuerUrl.trim() || !clientId.trim()) {
        setNotice({ kind: 'error', message: 'Issuer URL and Client ID are required for OIDC.' });
        return;
      }
      const parsedDomains = hostedDomains
        .split(',')
        .map((d) => d.trim())
        .filter(Boolean);
      payload = {
        name: trimmedName,
        protocol: 'oidc',
        provider_vendor: vendor,
        issuer_url: issuerUrl.trim(),
        client_id: clientId.trim(),
        client_secret: clientSecret.trim() || null,
        entra_tenant_id: vendor === 'entra' ? entraTenantId.trim() || null : null,
        allowed_hosted_domains:
          vendor === 'google_workspace' && parsedDomains.length > 0 ? parsedDomains : null,
        jit_enabled: jitEnabled,
        allow_email_linking: allowEmailLinking,
        enabled: providerEnabled,
      };
    }

    try {
      await createProvider.mutateAsync(payload);
      resetProviderForm();
      setShowAddProvider(false);
      setNotice({ kind: 'ok', message: `Identity provider "${trimmedName}" saved.` });
    } catch (err) {
      setNotice({
        kind: 'error',
        message: describeIdentityError(err, 'Could not create identity provider.'),
      });
    }
  };

  const handleToggleProvider = async (provider: IdentityProvider) => {
    setNotice(null);
    try {
      await updateProvider.mutateAsync({
        id: provider.id,
        body: { enabled: !provider.enabled },
      });
      setNotice({
        kind: 'ok',
        message: `${provider.name} ${provider.enabled ? 'disabled' : 'enabled'}.`,
      });
    } catch (err) {
      setNotice({
        kind: 'error',
        message: describeIdentityError(err, 'Could not update identity provider.'),
      });
    }
  };

  const handleTestProvider = async (provider: IdentityProvider) => {
    setNotice(null);
    try {
      const result = await testProvider.mutateAsync(provider.id);
      if (result.protocol === 'saml') {
        setNotice({
          kind: 'ok',
          message: `SAML configuration verified (${result.active_certificate_count ?? 0} active certificate${result.active_certificate_count === 1 ? '' : 's'}).`,
        });
      } else {
        setNotice({
          kind: 'ok',
          message: `OIDC discovery succeeded for ${result.issuer ?? provider.name}.`,
        });
      }
    } catch (err) {
      setNotice({
        kind: 'error',
        message: describeIdentityError(err, 'Provider verification failed.'),
      });
    }
  };

  const handleDeleteProvider = async (provider: IdentityProvider) => {
    setNotice(null);
    try {
      await deleteProvider.mutateAsync(provider.id);
      setNotice({ kind: 'ok', message: `Deleted identity provider "${provider.name}".` });
    } catch (err) {
      setNotice({
        kind: 'error',
        message: describeIdentityError(err, 'Could not delete identity provider.'),
      });
    }
  };

  const handleAddDomain = async (event: React.FormEvent) => {
    event.preventDefault();
    setNotice(null);
    const trimmed = domainInput.trim();
    if (!trimmed) return;
    try {
      const added = await addDomain.mutateAsync({ domain: trimmed });
      setDomainInput('');
      setNotice({
        kind: 'ok',
        message: `Claimed domain ${added.domain}. Publish the DNS TXT record to verify.`,
      });
    } catch (err) {
      setNotice({
        kind: 'error',
        message: describeIdentityError(err, 'Could not claim domain.'),
      });
    }
  };

  const handleVerifyDomain = async (domainId: string, domainName: string) => {
    setNotice(null);
    try {
      await verifyDomain.mutateAsync({ id: domainId });
      setNotice({ kind: 'ok', message: `Domain ${domainName} verified.` });
    } catch (err) {
      setNotice({
        kind: 'error',
        message: describeIdentityError(err, 'Could not verify domain.'),
      });
    }
  };

  const handleDeleteDomain = async (domainId: string, domainName: string) => {
    setNotice(null);
    try {
      await deleteDomain.mutateAsync(domainId);
      setNotice({ kind: 'ok', message: `Removed domain ${domainName}.` });
    } catch (err) {
      setNotice({
        kind: 'error',
        message: describeIdentityError(err, 'Could not remove domain.'),
      });
    }
  };

  const handleCreateScimToken = async (event: React.FormEvent) => {
    event.preventDefault();
    setNotice(null);
    const trimmed = scimTokenName.trim();
    if (!trimmed) return;
    try {
      const minted = await createScim.mutateAsync({ name: trimmed });
      setScimTokenName('');
      setCreatedScimToken(minted);
      setNotice({
        kind: 'ok',
        message: `SCIM token "${minted.name}" created. Copy the secret now — it will not be shown again.`,
      });
    } catch (err) {
      setNotice({
        kind: 'error',
        message: describeIdentityError(err, 'Could not create SCIM token.'),
      });
    }
  };

  const handleRevokeScimToken = async (tokenId: string, name: string) => {
    setNotice(null);
    try {
      await revokeScim.mutateAsync(tokenId);
      if (createdScimToken?.id === tokenId) {
        setCreatedScimToken(null);
      }
      setNotice({ kind: 'ok', message: `Revoked SCIM token "${name}".` });
    } catch (err) {
      setNotice({
        kind: 'error',
        message: describeIdentityError(err, 'Could not revoke SCIM token.'),
      });
    }
  };

  const providers = providersQuery.data?.items ?? [];
  const domains = domainsQuery.data?.items ?? [];
  const scimTokens = scimTokensQuery.data?.items ?? [];
  const activeScimCount = scimTokens.filter((t) => !t.revoked_at).length;

  return (
    <section aria-labelledby={`${idPrefix}-heading`} className="space-y-5">
      <div className="lc-surface-card overflow-hidden">
        <div className="border-b border-border px-5 py-4">
          <div className="flex flex-wrap items-center gap-2">
            <h2 id={`${idPrefix}-heading`} className="text-base font-semibold text-foreground">
              Identity &amp; SSO
            </h2>
            <PanelCapabilityBadge capability={ADMIN_PANEL_CAPABILITIES.identity} />
          </div>
          <p className="mt-1 text-sm text-foreground-muted">
            Configure OIDC 1.0 and SAML 2.0 identity providers, verified corporate domains, SSO
            enforcement policy, and SCIM 2.0 provisioning tokens. Changes update tenant
            authentication and are audited.
          </p>
        </div>

        {notice && !deadEnd ? (
          <div
            role={notice.kind === 'error' ? 'alert' : 'status'}
            className={
              notice.kind === 'error'
                ? 'flex items-center justify-between gap-3 border-b border-danger/30 bg-danger/5 px-5 py-3 text-sm text-foreground'
                : 'flex items-center justify-between gap-3 border-b border-border bg-surface-muted/50 px-5 py-3 text-sm text-foreground'
            }
          >
            <span>{notice.message}</span>
            <button
              type="button"
              onClick={() => setNotice(null)}
              className="text-xs text-foreground-muted hover:text-foreground"
            >
              Dismiss
            </button>
          </div>
        ) : null}

        <PanelBody
          label="identity configuration"
          isLoading={primaryLoading}
          error={primaryError}
          isEmpty={false}
          emptyMessage=""
          onRetry={refetchAll}
          deadEndStatuses={READ_DEAD_ENDS}
        >
          {/* 1. SSO Enforcement & Provisioning Policy */}
          <form onSubmit={handleSavePolicy} className="space-y-4 px-5 py-5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h3 className="text-sm font-semibold text-foreground">
                  SSO enforcement &amp; provisioning policy
                </h3>
                <p className="mt-0.5 text-xs text-foreground-muted">
                  Control whether local passwords remain permitted and whether SCIM 2.0 directory
                  sync is active.
                </p>
              </div>
              <button
                type="submit"
                disabled={updatePolicy.isPending}
                className="lc-btn-primary !min-h-[32px] !px-3 !text-xs"
              >
                {updatePolicy.isPending ? 'Saving…' : 'Save policy'}
              </button>
            </div>

            <div className="grid gap-4 sm:grid-cols-3">
              <div>
                <label
                  htmlFor={`${idPrefix}-auth-mode`}
                  className="block text-xs font-medium text-foreground-muted"
                >
                  Authentication mode
                </label>
                <select
                  id={`${idPrefix}-auth-mode`}
                  value={authMode}
                  onChange={(e) => setAuthMode(e.target.value as TenantAuthMode)}
                  className="mt-1.5 w-full rounded-[var(--r-md)] border border-border bg-surface px-2.5 py-1.5 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                >
                  {AUTH_MODE_OPTIONS.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </select>
                <p className="mt-1 text-xs text-foreground-muted">
                  {AUTH_MODE_OPTIONS.find((opt) => opt.value === authMode)?.help}
                </p>
              </div>

              <div>
                <label
                  htmlFor={`${idPrefix}-default-idp`}
                  className="block text-xs font-medium text-foreground-muted"
                >
                  Default identity provider
                </label>
                <select
                  id={`${idPrefix}-default-idp`}
                  value={defaultIdpId}
                  onChange={(e) => setDefaultIdpId(e.target.value)}
                  className="mt-1.5 w-full rounded-[var(--r-md)] border border-border bg-surface px-2.5 py-1.5 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                >
                  <option value="">First enabled provider</option>
                  {providers.map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.name} ({p.protocol.toUpperCase()})
                    </option>
                  ))}
                </select>
              </div>

              <div>
                <label
                  htmlFor={`${idPrefix}-break-glass-max`}
                  className="block text-xs font-medium text-foreground-muted"
                >
                  Break-glass admin limit
                </label>
                <input
                  id={`${idPrefix}-break-glass-max`}
                  type="number"
                  min={1}
                  max={5}
                  value={breakGlassMax}
                  onChange={(e) => setBreakGlassMax(Number(e.target.value) || 2)}
                  className="mt-1.5 w-full rounded-[var(--r-md)] border border-border bg-surface px-2.5 py-1.5 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                />
              </div>
            </div>

            <div className="flex items-center justify-between gap-4 border-t border-border pt-3">
              <div>
                <p className="text-sm font-medium text-foreground">SCIM 2.0 provisioning</p>
                <p className="text-xs text-foreground-muted">
                  Allow IdP bearer tokens to provision users and sync external group memberships.
                </p>
              </div>
              <label className="inline-flex cursor-pointer items-center gap-2">
                <input
                  type="checkbox"
                  role="switch"
                  checked={scimEnabled}
                  aria-label="Enable SCIM 2.0 provisioning"
                  onChange={(e) => setScimEnabled(e.target.checked)}
                  className="lc-switch"
                />
                <span className="text-xs font-medium text-foreground-muted">
                  {scimEnabled ? 'On' : 'Off'}
                </span>
              </label>
            </div>
          </form>
        </PanelBody>
      </div>

      {!primaryLoading && !primaryError ? (
        <>
          {/* 2. Identity Providers (OIDC 1.0 & SAML 2.0) */}
          <div className="lc-surface-card overflow-hidden">
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-5 py-4">
              <div>
                <h3 className="text-sm font-semibold text-foreground">
                  Identity providers (OIDC &amp; SAML 2.0)
                </h3>
                <p className="mt-0.5 text-xs text-foreground-muted">
                  SP-initiated SSO connections. OIDC client secrets and SAML SP keys live in the
                  encrypted vault.
                </p>
              </div>
              <button
                type="button"
                onClick={() => setShowAddProvider((open) => !open)}
                className="lc-btn-secondary !min-h-[32px] !px-3 !text-xs"
              >
                {showAddProvider ? 'Close form' : 'Add identity provider'}
              </button>
            </div>

            {showAddProvider ? (
              <form
                onSubmit={handleCreateProvider}
                aria-label="Add identity provider"
                className="space-y-4 border-b border-border bg-surface-muted/30 px-5 py-4"
              >
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-xs font-medium text-foreground-muted">Protocol</span>
                  <div role="radiogroup" aria-label="SSO protocol" className="inline-flex gap-1">
                    <button
                      type="button"
                      role="radio"
                      aria-checked={protocol === 'oidc'}
                      onClick={() => handleProtocolChange('oidc')}
                      className={
                        protocol === 'oidc'
                          ? 'rounded-[var(--r-md)] border border-accent bg-[var(--accent-weak)] px-3 py-1 text-xs font-semibold text-[var(--accent-strong)]'
                          : 'rounded-[var(--r-md)] border border-border bg-surface px-3 py-1 text-xs font-medium text-foreground-muted hover:text-foreground'
                      }
                    >
                      OIDC 1.0
                    </button>
                    <button
                      type="button"
                      role="radio"
                      aria-checked={protocol === 'saml'}
                      onClick={() => handleProtocolChange('saml')}
                      className={
                        protocol === 'saml'
                          ? 'rounded-[var(--r-md)] border border-accent bg-[var(--accent-weak)] px-3 py-1 text-xs font-semibold text-[var(--accent-strong)]'
                          : 'rounded-[var(--r-md)] border border-border bg-surface px-3 py-1 text-xs font-medium text-foreground-muted hover:text-foreground'
                      }
                    >
                      SAML 2.0
                    </button>
                  </div>
                </div>

                <div className="grid gap-3 sm:grid-cols-2">
                  <div>
                    <label
                      htmlFor={`${idPrefix}-idp-name`}
                      className="block text-xs font-medium text-foreground-muted"
                    >
                      Display name
                    </label>
                    <input
                      id={`${idPrefix}-idp-name`}
                      type="text"
                      required
                      value={providerName}
                      onChange={(e) => setProviderName(e.target.value)}
                      placeholder={protocol === 'saml' ? 'Okta SAML' : 'Corporate Keycloak'}
                      className="mt-1 w-full rounded-[var(--r-md)] border border-border bg-surface px-2.5 py-1.5 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                    />
                  </div>
                  <div>
                    <label
                      htmlFor={`${idPrefix}-idp-vendor`}
                      className="block text-xs font-medium text-foreground-muted"
                    >
                      Vendor profile
                    </label>
                    <select
                      id={`${idPrefix}-idp-vendor`}
                      value={vendor}
                      onChange={(e) => setVendor(e.target.value as IdentityProviderVendor)}
                      className="mt-1 w-full rounded-[var(--r-md)] border border-border bg-surface px-2.5 py-1.5 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                    >
                      {(protocol === 'saml' ? SAML_VENDORS : OIDC_VENDORS).map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>

                {protocol === 'oidc' ? (
                  <div className="grid gap-3 sm:grid-cols-2">
                    <div className="sm:col-span-2">
                      <label
                        htmlFor={`${idPrefix}-oidc-issuer`}
                        className="block text-xs font-medium text-foreground-muted"
                      >
                        Issuer URL
                      </label>
                      <input
                        id={`${idPrefix}-oidc-issuer`}
                        type="url"
                        required
                        value={issuerUrl}
                        onChange={(e) => setIssuerUrl(e.target.value)}
                        placeholder="https://idp.example.com/realms/acme"
                        className="mt-1 w-full rounded-[var(--r-md)] border border-border bg-surface px-2.5 py-1.5 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                      />
                    </div>
                    <div>
                      <label
                        htmlFor={`${idPrefix}-oidc-client-id`}
                        className="block text-xs font-medium text-foreground-muted"
                      >
                        Client ID
                      </label>
                      <input
                        id={`${idPrefix}-oidc-client-id`}
                        type="text"
                        required
                        value={clientId}
                        onChange={(e) => setClientId(e.target.value)}
                        className="mt-1 w-full rounded-[var(--r-md)] border border-border bg-surface px-2.5 py-1.5 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                      />
                    </div>
                    <div>
                      <label
                        htmlFor={`${idPrefix}-oidc-client-secret`}
                        className="block text-xs font-medium text-foreground-muted"
                      >
                        Client secret (optional, stored in vault)
                      </label>
                      <input
                        id={`${idPrefix}-oidc-client-secret`}
                        type="password"
                        autoComplete="new-password"
                        value={clientSecret}
                        onChange={(e) => setClientSecret(e.target.value)}
                        className="mt-1 w-full rounded-[var(--r-md)] border border-border bg-surface px-2.5 py-1.5 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                      />
                    </div>
                    {vendor === 'entra' ? (
                      <div className="sm:col-span-2">
                        <label
                          htmlFor={`${idPrefix}-entra-tid`}
                          className="block text-xs font-medium text-foreground-muted"
                        >
                          Microsoft Entra tenant ID
                        </label>
                        <input
                          id={`${idPrefix}-entra-tid`}
                          type="text"
                          required
                          value={entraTenantId}
                          onChange={(e) => setEntraTenantId(e.target.value)}
                          placeholder="00000000-0000-0000-0000-000000000000"
                          className="mt-1 w-full rounded-[var(--r-md)] border border-border bg-surface px-2.5 py-1.5 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                        />
                      </div>
                    ) : null}
                    {vendor === 'google_workspace' ? (
                      <div className="sm:col-span-2">
                        <label
                          htmlFor={`${idPrefix}-google-hd`}
                          className="block text-xs font-medium text-foreground-muted"
                        >
                          Allowed hosted domains (comma-separated)
                        </label>
                        <input
                          id={`${idPrefix}-google-hd`}
                          type="text"
                          required
                          value={hostedDomains}
                          onChange={(e) => setHostedDomains(e.target.value)}
                          placeholder="acme.com, acme.io"
                          className="mt-1 w-full rounded-[var(--r-md)] border border-border bg-surface px-2.5 py-1.5 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                        />
                      </div>
                    ) : null}
                  </div>
                ) : (
                  <div className="grid gap-3 sm:grid-cols-2">
                    <div>
                      <label
                        htmlFor={`${idPrefix}-saml-entity-id`}
                        className="block text-xs font-medium text-foreground-muted"
                      >
                        IdP Entity ID
                      </label>
                      <input
                        id={`${idPrefix}-saml-entity-id`}
                        type="text"
                        value={samlEntityId}
                        onChange={(e) => setSamlEntityId(e.target.value)}
                        placeholder="https://idp.example.com/saml/metadata"
                        className="mt-1 w-full rounded-[var(--r-md)] border border-border bg-surface px-2.5 py-1.5 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                      />
                    </div>
                    <div>
                      <label
                        htmlFor={`${idPrefix}-saml-sso-url`}
                        className="block text-xs font-medium text-foreground-muted"
                      >
                        IdP SSO URL (HTTP-Redirect)
                      </label>
                      <input
                        id={`${idPrefix}-saml-sso-url`}
                        type="url"
                        value={samlSsoUrl}
                        onChange={(e) => setSamlSsoUrl(e.target.value)}
                        placeholder="https://idp.example.com/saml/sso"
                        className="mt-1 w-full rounded-[var(--r-md)] border border-border bg-surface px-2.5 py-1.5 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                      />
                    </div>
                    <div className="sm:col-span-2">
                      <label
                        htmlFor={`${idPrefix}-saml-cert`}
                        className="block text-xs font-medium text-foreground-muted"
                      >
                        IdP X.509 Signing Certificate (PEM)
                      </label>
                      <textarea
                        id={`${idPrefix}-saml-cert`}
                        rows={4}
                        value={samlCertPem}
                        onChange={(e) => setSamlCertPem(e.target.value)}
                        placeholder="-----BEGIN CERTIFICATE-----&#10;...&#10;-----END CERTIFICATE-----"
                        className="mt-1 w-full rounded-[var(--r-md)] border border-border bg-surface px-2.5 py-1.5 font-mono text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                      />
                    </div>
                    <div className="sm:col-span-2">
                      <label
                        htmlFor={`${idPrefix}-saml-metadata-xml`}
                        className="block text-xs font-medium text-foreground-muted"
                      >
                        Or paste IdP Metadata XML (optional)
                      </label>
                      <textarea
                        id={`${idPrefix}-saml-metadata-xml`}
                        rows={3}
                        value={samlMetadataXml}
                        onChange={(e) => setSamlMetadataXml(e.target.value)}
                        placeholder="<md:EntityDescriptor ...>...</md:EntityDescriptor>"
                        className="mt-1 w-full rounded-[var(--r-md)] border border-border bg-surface px-2.5 py-1.5 font-mono text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                      />
                    </div>
                  </div>
                )}

                <div className="flex flex-wrap items-center gap-5 text-xs text-foreground">
                  <label className="inline-flex items-center gap-2">
                    <input
                      type="checkbox"
                      checked={providerEnabled}
                      onChange={(e) => setProviderEnabled(e.target.checked)}
                    />
                    <span>Enable immediately</span>
                  </label>
                  <label className="inline-flex items-center gap-2">
                    <input
                      type="checkbox"
                      checked={jitEnabled}
                      onChange={(e) => setJitEnabled(e.target.checked)}
                    />
                    <span>JIT user provisioning</span>
                  </label>
                  <label className="inline-flex items-center gap-2">
                    <input
                      type="checkbox"
                      checked={allowEmailLinking}
                      onChange={(e) => setAllowEmailLinking(e.target.checked)}
                    />
                    <span>Link existing email accounts</span>
                  </label>
                </div>

                <div className="flex items-center gap-2">
                  <button
                    type="submit"
                    disabled={createProvider.isPending}
                    className="lc-btn-primary !min-h-[32px] !px-3 !text-xs"
                  >
                    {createProvider.isPending ? 'Saving…' : 'Save provider'}
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      resetProviderForm();
                      setShowAddProvider(false);
                    }}
                    className="lc-btn-secondary !min-h-[32px] !px-3 !text-xs"
                  >
                    Cancel
                  </button>
                </div>
              </form>
            ) : null}

            {providers.length === 0 ? (
              <PanelEmpty message="No identity providers configured yet. Add an OIDC 1.0 or SAML 2.0 provider to enable enterprise SSO." />
            ) : (
              <div className="divide-y divide-border">
                {providers.map((provider) => (
                  <ProviderRow
                    key={provider.id}
                    provider={provider}
                    busy={updateProvider.isPending || deleteProvider.isPending}
                    testing={testProvider.isPending && testProvider.variables === provider.id}
                    onToggleEnabled={() => void handleToggleProvider(provider)}
                    onTest={() => void handleTestProvider(provider)}
                    onDelete={() => void handleDeleteProvider(provider)}
                    onCopied={(label) => setNotice({ kind: 'ok', message: `${label} copied.` })}
                  />
                ))}
              </div>
            )}
          </div>

          {/* 3. Verified Tenant Domains */}
          <div className="lc-surface-card overflow-hidden">
            <div className="border-b border-border px-5 py-4">
              <h3 className="text-sm font-semibold text-foreground">Verified corporate domains</h3>
              <p className="mt-0.5 text-xs text-foreground-muted">
                Unverified domains cannot route SSO or authorize JIT provisioning.
              </p>
            </div>

            <form
              onSubmit={handleAddDomain}
              className="flex flex-wrap items-center gap-2 border-b border-border px-5 py-3"
            >
              <label htmlFor={`${idPrefix}-domain-input`} className="sr-only">
                Corporate email domain
              </label>
              <input
                id={`${idPrefix}-domain-input`}
                type="text"
                value={domainInput}
                onChange={(e) => setDomainInput(e.target.value)}
                placeholder="acme.com"
                className="min-w-[220px] flex-1 rounded-[var(--r-md)] border border-border bg-surface px-2.5 py-1.5 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
              />
              <button
                type="submit"
                disabled={addDomain.isPending || !domainInput.trim()}
                className="lc-btn-secondary !min-h-[32px] !px-3 !text-xs"
              >
                {addDomain.isPending ? 'Adding…' : 'Claim domain'}
              </button>
            </form>

            {domains.length === 0 ? (
              <PanelEmpty message="No corporate domains claimed yet. Claim and verify your domain to enable email-based SSO routing." />
            ) : (
              <div className="divide-y divide-border">
                {domains.map((d) => (
                  <div
                    key={d.id}
                    className="flex flex-wrap items-center justify-between gap-3 px-5 py-3.5"
                  >
                    <div className="min-w-0 space-y-0.5">
                      <div className="flex items-center gap-2">
                        <span className="font-mono text-sm font-medium text-foreground">
                          {d.domain}
                        </span>
                        <StatusDot
                          tone={d.verified_at ? 'ok' : 'warn'}
                          label={d.verified_at ? 'Verified' : 'Pending verification'}
                        />
                      </div>
                      <p className="truncate font-mono text-xs text-foreground-muted">
                        TXT _lumen-verify.{d.domain} = {d.verification_token}
                      </p>
                    </div>
                    <div className="flex items-center gap-2">
                      {!d.verified_at ? (
                        <button
                          type="button"
                          disabled={verifyDomain.isPending}
                          onClick={() => void handleVerifyDomain(d.id, d.domain)}
                          className="lc-btn-secondary !min-h-[28px] !px-2.5 !text-xs"
                        >
                          Verify
                        </button>
                      ) : null}
                      <button
                        type="button"
                        disabled={deleteDomain.isPending}
                        onClick={() => void handleDeleteDomain(d.id, d.domain)}
                        className="lc-btn-secondary !min-h-[28px] !px-2.5 !text-xs text-danger"
                      >
                        Remove
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* 4. SCIM 2.0 Bearer Tokens */}
          <div className="lc-surface-card overflow-hidden">
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-5 py-4">
              <div>
                <h3 className="text-sm font-semibold text-foreground">SCIM 2.0 bearer tokens</h3>
                <p className="mt-0.5 text-xs text-foreground-muted">
                  Up to 2 active tokens per tenant for zero-downtime directory rollover (
                  {activeScimCount}/2 active).
                </p>
              </div>
            </div>

            {createdScimToken ? (
              <div
                role="status"
                aria-label="New SCIM bearer token"
                className="space-y-2 border-b border-border bg-surface-muted/60 px-5 py-4"
              >
                <div className="flex items-center justify-between gap-2">
                  <p className="text-xs font-semibold text-foreground">
                    Save this SCIM bearer token now — it cannot be retrieved again
                  </p>
                  <button
                    type="button"
                    onClick={() => setCreatedScimToken(null)}
                    className="text-xs text-foreground-muted hover:text-foreground"
                  >
                    Dismiss
                  </button>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <code className="flex-1 break-all rounded-[var(--r-sm)] border border-border bg-surface px-2.5 py-1.5 font-mono text-xs text-foreground">
                    {createdScimToken.token}
                  </code>
                  <button
                    type="button"
                    onClick={() => {
                      void copyText(createdScimToken.token);
                      setNotice({ kind: 'ok', message: 'SCIM bearer token copied.' });
                    }}
                    className="lc-btn-secondary !min-h-[30px] !px-2.5 !text-xs"
                  >
                    Copy token
                  </button>
                </div>
              </div>
            ) : null}

            <form
              onSubmit={handleCreateScimToken}
              className="flex flex-wrap items-center gap-2 border-b border-border px-5 py-3"
            >
              <label htmlFor={`${idPrefix}-scim-token-name`} className="sr-only">
                SCIM token label
              </label>
              <input
                id={`${idPrefix}-scim-token-name`}
                type="text"
                value={scimTokenName}
                onChange={(e) => setScimTokenName(e.target.value)}
                placeholder="Okta directory sync"
                className="min-w-[220px] flex-1 rounded-[var(--r-md)] border border-border bg-surface px-2.5 py-1.5 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
              />
              <button
                type="submit"
                disabled={createScim.isPending || !scimTokenName.trim() || activeScimCount >= 2}
                className="lc-btn-secondary !min-h-[32px] !px-3 !text-xs"
              >
                {createScim.isPending ? 'Creating…' : 'Create SCIM token'}
              </button>
            </form>

            {scimTokens.length === 0 ? (
              <PanelEmpty message="No SCIM bearer tokens created yet. Mint a token to connect Okta, Microsoft Entra ID, or Keycloak directory sync." />
            ) : (
              <div className="divide-y divide-border">
                {scimTokens.map((token) => (
                  <div
                    key={token.id}
                    className="flex flex-wrap items-center justify-between gap-3 px-5 py-3.5"
                  >
                    <div className="min-w-0 space-y-0.5">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-sm font-medium text-foreground">{token.name}</span>
                        <code className="rounded-[var(--r-sm)] border border-border bg-surface-muted px-1.5 py-0.5 font-mono text-[11px] text-foreground-muted">
                          {token.token_prefix}…
                        </code>
                        <StatusDot
                          tone={token.revoked_at ? 'danger' : 'ok'}
                          label={token.revoked_at ? 'Revoked' : 'Active'}
                        />
                      </div>
                      <p className="text-xs text-foreground-muted">
                        Created {formatDate(token.created_at)} · Last used{' '}
                        {formatDate(token.last_used_at)}
                        {token.expires_at ? ` · Expires ${formatDate(token.expires_at)}` : ''}
                      </p>
                    </div>
                    {!token.revoked_at ? (
                      <button
                        type="button"
                        disabled={revokeScim.isPending}
                        onClick={() => void handleRevokeScimToken(token.id, token.name)}
                        className="lc-btn-secondary !min-h-[28px] !px-2.5 !text-xs text-danger"
                      >
                        Revoke
                      </button>
                    ) : null}
                  </div>
                ))}
              </div>
            )}
          </div>
        </>
      ) : null}
    </section>
  );
}
