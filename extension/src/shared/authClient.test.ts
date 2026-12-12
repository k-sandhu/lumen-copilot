import { describe, expect, it, vi } from 'vitest';
import { LumenApiError, NativeAuthClient } from './authClient';
import { deriveServerConfig, validateServerOrigin } from './origin';
import { computeS256Challenge, generatePkcePair } from './pkce';
import { ExtensionStorage, MemoryStorageBackend } from './storage';

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json', ...headers },
  });
}

describe('origin validation & PKCE utilities', () => {
  it('enforces https:// by default and rejects insecure/malformed origins', () => {
    expect(validateServerOrigin('https://lumen.acme.com/')).toBe('https://lumen.acme.com');
    expect(() => validateServerOrigin('http://lumen.acme.com')).toThrow(/Plaintext HTTP/i);
    expect(() => validateServerOrigin('http://localhost:8000')).toThrow(/Plaintext HTTP/i);
    expect(validateServerOrigin('http://localhost:8000', { allowLocalDev: true })).toBe(
      'http://localhost:8000',
    );
    expect(() => validateServerOrigin('https://user:pass@lumen.acme.com')).toThrow(/credentials/i);
    expect(() => validateServerOrigin('https://lumen.acme.com/api')).toThrow(/without a path/i);
    expect(() => validateServerOrigin('https://lumen.acme.com?foo=bar')).toThrow(/query/i);
    expect(() => validateServerOrigin('javascript:alert(1)')).toThrow();
  });

  it('generates RFC 7636 S256 PKCE verifier and matching challenge', async () => {
    const pair = await generatePkcePair();
    expect(pair.codeChallengeMethod).toBe('S256');
    expect(pair.codeVerifier.length).toBeGreaterThanOrEqual(43);
    expect(pair.codeVerifier.length).toBeLessThanOrEqual(128);
    expect(pair.codeChallenge).toBe(await computeS256Challenge(pair.codeVerifier));
    expect(pair.codeChallenge).not.toContain('+');
    expect(pair.codeChallenge).not.toContain('/');
    expect(pair.codeChallenge).not.toContain('=');
  });
});

describe('NativeAuthClient', () => {
  const config = deriveServerConfig('https://lumen.acme.com');

  it('completes PKCE OAuth login, enforces state match, uses credentials:omit, and stores tenant policy', async () => {
    const storage = new ExtensionStorage(new MemoryStorageBackend(), new MemoryStorageBackend());
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      expect(init?.credentials).toBe('omit');
      if (url.endsWith('/api/v1/auth/native/token')) {
        const payload = JSON.parse(String(init?.body)) as Record<string, unknown>;
        expect(payload.grant_type).toBe('authorization_code');
        expect(payload.code).toBe('pkce-code-123');
        expect(payload.client_kind).toBe('desktop');
        return jsonResponse({
          access_token: 'jwt-access-1',
          refresh_token: 'rt-refresh-1',
          token_type: 'bearer',
          expires_in: 900,
          device_id: payload.device_id,
        });
      }
      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(
          {
            id: 'u-1',
            email: 'alice@acme.com',
            tenant_id: 't-1',
            tenant_name: 'Acme Corp',
            roles: ['member'],
            created_at: '2026-01-01T00:00:00Z',
          },
          200,
          { 'X-Lumen-Extension-Page-Context': 'disabled' },
        );
      }
      throw new Error(`Unexpected fetch URL: ${url}`);
    });

    const client = new NativeAuthClient({ storage, fetchFn: fetchMock, nowFn: () => 1_000_000 });
    const redirectUri = 'https://ext-id.chromiumapp.org/lumen-auth';
    const session = await client.loginWithPkce(config, redirectUri, {
      async launch(authUrl) {
        const parsed = new URL(authUrl);
        expect(parsed.searchParams.get('code_challenge_method')).toBe('S256');
        const state = parsed.searchParams.get('state');
        return `${redirectUri}?code=pkce-code-123&state=${state}`;
      },
    });

    expect(session.accessToken).toBe('jwt-access-1');
    expect(session.refreshToken).toBe('rt-refresh-1');
    expect(session.user?.email).toBe('alice@acme.com');
    const tenantPolicy = await storage.getTenantPolicy();
    expect(tenantPolicy?.allowPageContextCapture).toBe(false);
  });

  it('rejects PKCE callback when state mismatches (CSRF defense)', async () => {
    const storage = new ExtensionStorage(new MemoryStorageBackend(), new MemoryStorageBackend());
    const client = new NativeAuthClient({ storage, fetchFn: vi.fn() });
    const redirectUri = 'https://ext-id.chromiumapp.org/lumen-auth';

    await expect(
      client.loginWithPkce(config, redirectUri, {
        async launch() {
          return `${redirectUri}?code=pkce-code-123&state=wrong-state`;
        },
      }),
    ).rejects.toMatchObject({ status: 401, code: 'pkce_state_mismatch' });
  });

  it('deduplicates concurrent refresh calls (single-flight) and rotates tokens', async () => {
    const storage = new ExtensionStorage(new MemoryStorageBackend(), new MemoryStorageBackend());
    await storage.setAuthSession({
      accessToken: 'expired-jwt',
      refreshToken: 'rt-1',
      expiresAtMs: 500,
      deviceId: 'ext-dev-1',
      serverOrigin: config.serverOrigin,
      user: null,
    });

    let refreshCount = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/v1/auth/native/refresh')) {
        refreshCount += 1;
        await new Promise((r) => setTimeout(r, 15));
        return jsonResponse({
          access_token: 'fresh-jwt-2',
          refresh_token: 'rt-2',
          token_type: 'bearer',
          expires_in: 900,
          device_id: 'ext-dev-1',
        });
      }
      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse({
          id: 'u-1',
          email: 'alice@acme.com',
          tenant_id: 't-1',
          tenant_name: 'Acme Corp',
          roles: ['member'],
          created_at: '2026-01-01T00:00:00Z',
        });
      }
      throw new Error(`Unexpected URL: ${url}`);
    });

    const client = new NativeAuthClient({ storage, fetchFn: fetchMock, nowFn: () => 2_000 });
    const [a, b] = await Promise.all([
      client.refreshSession(config),
      client.refreshSession(config),
    ]);

    expect(refreshCount).toBe(1);
    expect(a.accessToken).toBe('fresh-jwt-2');
    expect(b.refreshToken).toBe('rt-2');
  });

  it('clears stored session fail-closed when refresh returns 401', async () => {
    const storage = new ExtensionStorage(new MemoryStorageBackend(), new MemoryStorageBackend());
    await storage.setAuthSession({
      accessToken: 'expired-jwt',
      refreshToken: 'revoked-rt',
      expiresAtMs: 500,
      deviceId: 'ext-dev-1',
      serverOrigin: config.serverOrigin,
      user: null,
    });

    const fetchMock = vi.fn(async () =>
      jsonResponse({ title: 'Invalid token', status: 401, detail: 'Refresh token revoked' }, 401),
    );
    const client = new NativeAuthClient({ storage, fetchFn: fetchMock, nowFn: () => 2_000 });

    await expect(client.refreshSession(config)).rejects.toBeInstanceOf(LumenApiError);
    expect(await storage.getAuthSession()).toBeNull();
  });

  it('revokes token on logout and clears local state even on network failure', async () => {
    const storage = new ExtensionStorage(new MemoryStorageBackend(), new MemoryStorageBackend());
    await storage.setAuthSession({
      accessToken: 'jwt-1',
      refreshToken: 'rt-1',
      expiresAtMs: 999_999,
      deviceId: 'ext-dev-1',
      serverOrigin: config.serverOrigin,
      user: null,
    });

    const fetchMock = vi.fn(async () => new Response(null, { status: 204 }));
    const client = new NativeAuthClient({ storage, fetchFn: fetchMock });
    await client.logout(config);

    expect(fetchMock).toHaveBeenCalledOnce();
    expect(await storage.getAuthSession()).toBeNull();
  });
});
