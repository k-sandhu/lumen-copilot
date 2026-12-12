import { generatePkcePair, type PkcePair } from './pkce';
import type { ExtensionStorage } from './storage';
import type {
  AuthSession,
  CurrentUser,
  NativeAuthorizeResponse,
  NativeTokenResponse,
  ProblemDetail,
  ServerConfig,
  TenantExtensionPolicy,
} from './types';

export type FetchLike = typeof fetch;

const ACCESS_TOKEN_REFRESH_SKEW_MS = 30_000;

export class LumenApiError extends Error {
  readonly status: number;
  readonly code?: string;
  readonly detail?: string;

  constructor(message: string, status: number, options?: { code?: string; detail?: string }) {
    super(message);
    this.name = 'LumenApiError';
    this.status = status;
    this.code = options?.code;
    this.detail = options?.detail;
  }
}

export async function parseErrorResponse(response: Response): Promise<LumenApiError> {
  let problem: Partial<ProblemDetail> | null = null;
  try {
    const body = (await response.json()) as unknown;
    if (body && typeof body === 'object') {
      problem = body as Partial<ProblemDetail>;
    }
  } catch {
    // non-JSON error body
  }

  const fallbackByStatus: Record<number, string> = {
    401: 'Authentication required. Please sign in to Lumen Copilot.',
    403: 'Access denied by Lumen server policy or permissions.',
    404: 'Requested resource was not found or is not accessible.',
    422: 'Request validation failed.',
    429: 'Rate limit exceeded. Please retry shortly.',
  };

  const detail = typeof problem?.detail === 'string' ? problem.detail : undefined;
  const title = typeof problem?.title === 'string' ? problem.title : undefined;
  const code = typeof problem?.code === 'string' ? problem.code : undefined;
  const message =
    detail ||
    title ||
    fallbackByStatus[response.status] ||
    `Lumen server returned HTTP ${response.status}`;

  return new LumenApiError(message, response.status, { code, detail });
}

export interface WebAuthFlowLauncher {
  launch(authUrl: string, redirectUri: string): Promise<string>;
}

export interface AuthClientOptions {
  readonly storage: ExtensionStorage;
  readonly fetchFn?: FetchLike;
  readonly nowFn?: () => number;
}

/**
 * Native PKCE OAuth2 + rotating refresh-token client for Lumen Copilot.
 *
 * Security invariants (ADR-0045 §3.2, Issue #1133 AC-1 / AC-N):
 * - Always sends `credentials: 'omit'` so browser cookies from other tabs are NEVER sent.
 * - Uses S256 PKCE (`code_challenge_method: "S256"`) and validates returned `state` strictly.
 * - Deduplicates concurrent 401 refresh calls via single-flight promise so rotating
 *   refresh tokens never trigger false replay revocation.
 * - Clears stored session fail-closed when refresh returns 401/403.
 */
export class NativeAuthClient {
  private readonly storage: ExtensionStorage;
  private readonly fetchFn: FetchLike;
  private readonly nowFn: () => number;
  private inFlightRefresh: Promise<AuthSession> | null = null;

  constructor(options: AuthClientOptions) {
    this.storage = options.storage;
    this.fetchFn = options.fetchFn ?? ((input, init) => fetch(input, init));
    this.nowFn = options.nowFn ?? (() => Date.now());
  }

  /** Probe `<origin>/health` to confirm server reachability before sign-in. */
  async probeHealth(config: ServerConfig): Promise<{ ok: boolean; status: number }> {
    const response = await this.fetchFn(`${config.serverOrigin}/health`, {
      method: 'GET',
      credentials: 'omit',
      headers: { Accept: 'application/json' },
    });
    return { ok: response.ok, status: response.status };
  }

  /**
   * Build the PKCE authorize URL for browser-mediated sign-in (works with both
   * local credentials and enterprise OIDC SSO on the Lumen web app).
   */
  async createPkceAuthRequest(
    config: ServerConfig,
    redirectUri: string,
  ): Promise<{ authorizeUrl: string; pkce: PkcePair; deviceId: string }> {
    const pkce = await generatePkcePair();
    const deviceId = await this.storage.getOrCreateDeviceId();
    const url = new URL(`${config.serverOrigin}/login`);
    url.searchParams.set('native_pkce', '1');
    url.searchParams.set('code_challenge', pkce.codeChallenge);
    url.searchParams.set('code_challenge_method', pkce.codeChallengeMethod);
    url.searchParams.set('redirect_uri', redirectUri);
    url.searchParams.set('device_id', deviceId);
    url.searchParams.set('state', pkce.state);
    return { authorizeUrl: url.toString(), pkce, deviceId };
  }

  /**
   * Call `POST /api/v1/auth/native/authorize` when an already-authenticated bearer
   * token is available to mint a single-use 60s PKCE authorization code.
   */
  async requestAuthorizationCode(
    config: ServerConfig,
    bearerToken: string,
    params: {
      codeChallenge: string;
      redirectUri: string;
      deviceId: string;
      state: string;
    },
  ): Promise<NativeAuthorizeResponse> {
    const response = await this.fetchFn(`${config.apiBaseUrl}/auth/native/authorize`, {
      method: 'POST',
      credentials: 'omit',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json',
        Authorization: `Bearer ${bearerToken}`,
      },
      body: JSON.stringify({
        code_challenge: params.codeChallenge,
        code_challenge_method: 'S256',
        redirect_uri: params.redirectUri,
        device_id: params.deviceId,
        state: params.state,
      }),
    });

    if (!response.ok) {
      throw await parseErrorResponse(response);
    }
    return (await response.json()) as NativeAuthorizeResponse;
  }

  /**
   * Parse and validate a PKCE redirect callback URL, verifying `state` matches
   * before extracting the single-use `code`.
   */
  parsePkceCallback(callbackUrl: string, expectedState: string): { code: string } {
    let parsed: URL;
    try {
      parsed = new URL(callbackUrl);
    } catch {
      throw new LumenApiError('Malformed OAuth redirect callback URL.', 400, {
        code: 'invalid_callback',
      });
    }

    const errorParam = parsed.searchParams.get('error');
    if (errorParam) {
      const description = parsed.searchParams.get('error_description') || errorParam;
      throw new LumenApiError(`Sign-in was cancelled or rejected: ${description}`, 401, {
        code: errorParam,
      });
    }

    const returnedState = parsed.searchParams.get('state');
    if (!returnedState || returnedState !== expectedState) {
      throw new LumenApiError('PKCE state mismatch — aborting sign-in.', 401, {
        code: 'pkce_state_mismatch',
      });
    }

    const code = parsed.searchParams.get('code');
    if (!code) {
      throw new LumenApiError('Missing authorization code in OAuth callback.', 401, {
        code: 'missing_code',
      });
    }

    return { code };
  }

  /**
   * Complete the full PKCE browser login flow using a launcher (e.g.
   * `chrome.identity.launchWebAuthFlow`) and exchange the code via
   * `POST /api/v1/auth/native/token`.
   */
  async loginWithPkce(
    config: ServerConfig,
    redirectUri: string,
    launcher: WebAuthFlowLauncher,
  ): Promise<AuthSession> {
    const { authorizeUrl, pkce, deviceId } = await this.createPkceAuthRequest(config, redirectUri);
    const callbackUrl = await launcher.launch(authorizeUrl, redirectUri);
    const { code } = this.parsePkceCallback(callbackUrl, pkce.state);
    return this.exchangeAuthorizationCode(config, {
      code,
      codeVerifier: pkce.codeVerifier,
      redirectUri,
      deviceId,
    });
  }

  /** Exchange a single-use PKCE authorization code via `POST /api/v1/auth/native/token`. */
  async exchangeAuthorizationCode(
    config: ServerConfig,
    params: {
      code: string;
      codeVerifier: string;
      redirectUri: string;
      deviceId: string;
    },
  ): Promise<AuthSession> {
    const response = await this.fetchFn(`${config.apiBaseUrl}/auth/native/token`, {
      method: 'POST',
      credentials: 'omit',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json',
      },
      body: JSON.stringify({
        grant_type: 'authorization_code',
        code: params.code,
        code_verifier: params.codeVerifier,
        redirect_uri: params.redirectUri,
        device_id: params.deviceId,
        client_kind: 'desktop',
      }),
    });

    if (!response.ok) {
      throw await parseErrorResponse(response);
    }

    const tokens = (await response.json()) as NativeTokenResponse;
    return this.persistIssuedTokens(config, tokens);
  }

  /**
   * App-managed email + password sign-in via `POST /api/v1/auth/native/token`
   * (`grant_type: "password"`), useful for local development deployments.
   */
  async loginWithPassword(
    config: ServerConfig,
    email: string,
    password: string,
  ): Promise<AuthSession> {
    const deviceId = await this.storage.getOrCreateDeviceId();
    const response = await this.fetchFn(`${config.apiBaseUrl}/auth/native/token`, {
      method: 'POST',
      credentials: 'omit',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json',
      },
      body: JSON.stringify({
        grant_type: 'password',
        email: email.trim(),
        password,
        device_id: deviceId,
        client_kind: 'desktop',
      }),
    });

    if (!response.ok) {
      throw await parseErrorResponse(response);
    }

    const tokens = (await response.json()) as NativeTokenResponse;
    return this.persistIssuedTokens(config, tokens);
  }

  /** Return a fresh access token, proactively refreshing when within 30s of expiry. */
  async getValidAccessToken(config: ServerConfig): Promise<string> {
    const session = await this.storage.getAuthSession();
    if (!session || session.serverOrigin !== config.serverOrigin) {
      throw new LumenApiError('Not signed in to this Lumen server.', 401, {
        code: 'unauthenticated',
      });
    }

    if (
      session.accessToken.length > 0 &&
      this.nowFn() + ACCESS_TOKEN_REFRESH_SKEW_MS < session.expiresAtMs
    ) {
      return session.accessToken;
    }

    const refreshed = await this.refreshSession(config);
    return refreshed.accessToken;
  }

  /**
   * Single-flight refresh rotation via `POST /api/v1/auth/native/refresh`.
   * On 401/403 (revoked/replayed/expired), clears the local session fail-closed.
   */
  async refreshSession(config: ServerConfig): Promise<AuthSession> {
    if (this.inFlightRefresh) {
      return this.inFlightRefresh;
    }

    const task = this.performRefresh(config).finally(() => {
      this.inFlightRefresh = null;
    });
    this.inFlightRefresh = task;
    return task;
  }

  private async performRefresh(config: ServerConfig): Promise<AuthSession> {
    const existing = await this.storage.getAuthSession();
    if (!existing || existing.serverOrigin !== config.serverOrigin || !existing.refreshToken) {
      throw new LumenApiError('Session expired. Please sign in again.', 401, {
        code: 'unauthenticated',
      });
    }

    const response = await this.fetchFn(`${config.apiBaseUrl}/auth/native/refresh`, {
      method: 'POST',
      credentials: 'omit',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json',
      },
      body: JSON.stringify({
        refresh_token: existing.refreshToken,
        device_id: existing.deviceId,
        client_kind: 'desktop',
      }),
    });

    if (!response.ok) {
      const error = await parseErrorResponse(response);
      if (error.status === 401 || error.status === 403) {
        await this.storage.clearAuthSession();
      }
      throw error;
    }

    const tokens = (await response.json()) as NativeTokenResponse;
    return this.persistIssuedTokens(config, tokens, existing.user);
  }

  /** Fetch `/api/v1/auth/me` and optional tenant extension policy headers. */
  async fetchCurrentUser(config: ServerConfig, accessToken: string): Promise<CurrentUser> {
    const response = await this.fetchFn(`${config.apiBaseUrl}/auth/me`, {
      method: 'GET',
      credentials: 'omit',
      headers: {
        Accept: 'application/json',
        Authorization: `Bearer ${accessToken}`,
      },
    });

    if (!response.ok) {
      throw await parseErrorResponse(response);
    }

    const policyHeader = response.headers.get('x-lumen-extension-page-context');
    if (policyHeader !== null) {
      const normalized = policyHeader.trim().toLowerCase();
      if (normalized === 'disabled' || normalized === 'false' || normalized === '0') {
        const tenantPolicy: TenantExtensionPolicy = {
          allowPageContextCapture: false,
          reason: 'Disabled by tenant administrator policy (server header).',
        };
        await this.storage.setTenantPolicy(tenantPolicy);
      } else if (normalized === 'enabled' || normalized === 'true' || normalized === '1') {
        await this.storage.setTenantPolicy({ allowPageContextCapture: true });
      }
    }

    const raw = (await response.json()) as CurrentUser & {
      extension_page_context_enabled?: boolean;
    };
    if (typeof raw.extension_page_context_enabled === 'boolean') {
      await this.storage.setTenantPolicy({
        allowPageContextCapture: raw.extension_page_context_enabled,
        reason: raw.extension_page_context_enabled
          ? undefined
          : 'Disabled by tenant administrator policy.',
      });
    }

    return raw;
  }

  /** Revoke native refresh token via `POST /api/v1/auth/native/logout` and clear local tokens. */
  async logout(config: ServerConfig, revokeAllDeviceTokens = false): Promise<void> {
    const session = await this.storage.getAuthSession();
    try {
      if (session && session.accessToken) {
        await this.fetchFn(`${config.apiBaseUrl}/auth/native/logout`, {
          method: 'POST',
          credentials: 'omit',
          headers: {
            'Content-Type': 'application/json',
            Accept: 'application/json',
            Authorization: `Bearer ${session.accessToken}`,
          },
          body: JSON.stringify({
            refresh_token: session.refreshToken,
            device_id: session.deviceId,
            client_kind: 'desktop',
            revoke_all_device_tokens: revokeAllDeviceTokens,
          }),
        });
      }
    } finally {
      await this.storage.clearAuthSession();
    }
  }

  private async persistIssuedTokens(
    config: ServerConfig,
    tokens: NativeTokenResponse,
    fallbackUser: CurrentUser | null = null,
  ): Promise<AuthSession> {
    const expiresAtMs = this.nowFn() + Math.max(30, tokens.expires_in) * 1000;
    let user = fallbackUser;
    try {
      user = await this.fetchCurrentUser(config, tokens.access_token);
    } catch {
      // Keep fallback user if `/me` transiently fails; token pair is still valid.
    }

    const session: AuthSession = {
      accessToken: tokens.access_token,
      refreshToken: tokens.refresh_token,
      expiresAtMs,
      deviceId: tokens.device_id,
      serverOrigin: config.serverOrigin,
      user,
    };
    await this.storage.setAuthSession(session);
    return session;
  }
}
