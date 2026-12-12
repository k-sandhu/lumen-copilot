import { generateDeviceId } from './pkce';
import type {
  AuthSession,
  PendingSidePanelAction,
  ServerConfig,
  TenantExtensionPolicy,
} from './types';

export interface StorageBackend {
  get(keys: string[]): Promise<Record<string, unknown>>;
  set(items: Record<string, unknown>): Promise<void>;
  remove(keys: string[]): Promise<void>;
}

const KEYS = {
  serverConfig: 'lumen.serverConfig',
  deviceId: 'lumen.deviceId',
  refreshToken: 'lumen.refreshToken',
  authMeta: 'lumen.authMeta',
  accessToken: 'lumen.accessToken',
  tenantPolicy: 'lumen.tenantPolicy',
  pendingAction: 'lumen.pendingAction',
} as const;

interface StoredAuthMeta {
  readonly expiresAtMs: number;
  readonly deviceId: string;
  readonly serverOrigin: string;
  readonly user: AuthSession['user'];
}

export class MemoryStorageBackend implements StorageBackend {
  private readonly store = new Map<string, unknown>();

  async get(keys: string[]): Promise<Record<string, unknown>> {
    const out: Record<string, unknown> = {};
    for (const key of keys) {
      if (this.store.has(key)) {
        out[key] = this.store.get(key);
      }
    }
    return out;
  }

  async set(items: Record<string, unknown>): Promise<void> {
    for (const [k, v] of Object.entries(items)) {
      this.store.set(k, v);
    }
  }

  async remove(keys: string[]): Promise<void> {
    for (const key of keys) {
      this.store.delete(key);
    }
  }
}

function chromeAreaToBackend(area: chrome.storage.StorageArea): StorageBackend {
  return {
    get: (keys) => area.get(keys),
    set: (items) => area.set(items),
    remove: (keys) => area.remove(keys),
  };
}

/**
 * Typed extension storage wrapper.
 *
 * Security hygiene:
 * - Short-lived access tokens live in `chrome.storage.session` (in-memory, wiped on browser close)
 *   when available, falling back to local storage only if session storage is unavailable.
 * - Server config, opaque device ID, and rotating refresh token live in `chrome.storage.local`
 *   (extension-origin isolated; never accessible to any webpage).
 * - `clearAll()` atomically erases all auth tokens, user metadata, server config, and cached state.
 */
export class ExtensionStorage {
  private readonly local: StorageBackend;
  private readonly session: StorageBackend;

  constructor(local?: StorageBackend, session?: StorageBackend) {
    if (local && session) {
      this.local = local;
      this.session = session;
      return;
    }
    if (typeof chrome !== 'undefined' && chrome.storage?.local) {
      this.local = local ?? chromeAreaToBackend(chrome.storage.local);
      this.session =
        session ??
        (chrome.storage.session ? chromeAreaToBackend(chrome.storage.session) : this.local);
      return;
    }
    const fallback = new MemoryStorageBackend();
    this.local = local ?? fallback;
    this.session = session ?? new MemoryStorageBackend();
  }

  async getOrCreateDeviceId(): Promise<string> {
    const data = await this.local.get([KEYS.deviceId]);
    const existing = data[KEYS.deviceId];
    if (typeof existing === 'string' && existing.length >= 8) {
      return existing;
    }
    const created = generateDeviceId();
    await this.local.set({ [KEYS.deviceId]: created });
    return created;
  }

  async getServerConfig(): Promise<ServerConfig | null> {
    const data = await this.local.get([KEYS.serverConfig]);
    const raw = data[KEYS.serverConfig];
    if (!raw || typeof raw !== 'object') {
      return null;
    }
    const candidate = raw as Partial<ServerConfig>;
    if (
      typeof candidate.serverOrigin === 'string' &&
      typeof candidate.apiBaseUrl === 'string' &&
      typeof candidate.wsBaseUrl === 'string'
    ) {
      return {
        serverOrigin: candidate.serverOrigin,
        apiBaseUrl: candidate.apiBaseUrl,
        wsBaseUrl: candidate.wsBaseUrl,
        allowLocalDev: Boolean(candidate.allowLocalDev),
      };
    }
    return null;
  }

  async setServerConfig(config: ServerConfig | null): Promise<void> {
    if (config === null) {
      await this.local.remove([KEYS.serverConfig]);
      return;
    }
    await this.local.set({ [KEYS.serverConfig]: config });
  }

  async getAuthSession(): Promise<AuthSession | null> {
    const [localData, sessionData] = await Promise.all([
      this.local.get([KEYS.refreshToken, KEYS.authMeta]),
      this.session.get([KEYS.accessToken]),
    ]);
    const refreshToken = localData[KEYS.refreshToken];
    const meta = localData[KEYS.authMeta] as StoredAuthMeta | undefined;
    const accessToken = sessionData[KEYS.accessToken];

    if (
      typeof refreshToken !== 'string' ||
      !refreshToken ||
      !meta ||
      typeof meta.serverOrigin !== 'string' ||
      typeof meta.deviceId !== 'string'
    ) {
      return null;
    }

    return {
      accessToken: typeof accessToken === 'string' ? accessToken : '',
      refreshToken,
      expiresAtMs: typeof meta.expiresAtMs === 'number' ? meta.expiresAtMs : 0,
      deviceId: meta.deviceId,
      serverOrigin: meta.serverOrigin,
      user: meta.user ?? null,
    };
  }

  async setAuthSession(session: AuthSession): Promise<void> {
    const meta: StoredAuthMeta = {
      expiresAtMs: session.expiresAtMs,
      deviceId: session.deviceId,
      serverOrigin: session.serverOrigin,
      user: session.user,
    };
    await Promise.all([
      this.local.set({
        [KEYS.refreshToken]: session.refreshToken,
        [KEYS.authMeta]: meta,
      }),
      this.session.set({
        [KEYS.accessToken]: session.accessToken,
      }),
    ]);
  }

  async clearAuthSession(): Promise<void> {
    await Promise.all([
      this.local.remove([KEYS.refreshToken, KEYS.authMeta, KEYS.tenantPolicy]),
      this.session.remove([KEYS.accessToken, KEYS.pendingAction]),
    ]);
  }

  async getTenantPolicy(): Promise<TenantExtensionPolicy | null> {
    const data = await this.local.get([KEYS.tenantPolicy]);
    const raw = data[KEYS.tenantPolicy];
    if (!raw || typeof raw !== 'object') {
      return null;
    }
    const candidate = raw as Partial<TenantExtensionPolicy>;
    if (typeof candidate.allowPageContextCapture === 'boolean') {
      return {
        allowPageContextCapture: candidate.allowPageContextCapture,
        reason: typeof candidate.reason === 'string' ? candidate.reason : undefined,
      };
    }
    return null;
  }

  async setTenantPolicy(policy: TenantExtensionPolicy | null): Promise<void> {
    if (policy === null) {
      await this.local.remove([KEYS.tenantPolicy]);
      return;
    }
    await this.local.set({ [KEYS.tenantPolicy]: policy });
  }

  async setPendingAction(action: PendingSidePanelAction | null): Promise<void> {
    if (action === null) {
      await this.session.remove([KEYS.pendingAction]);
      return;
    }
    await this.session.set({ [KEYS.pendingAction]: action });
  }

  async consumePendingAction(): Promise<PendingSidePanelAction | null> {
    const data = await this.session.get([KEYS.pendingAction]);
    const raw = data[KEYS.pendingAction] as PendingSidePanelAction | undefined;
    if (!raw) {
      return null;
    }
    await this.session.remove([KEYS.pendingAction]);
    return raw;
  }

  async clearAll(): Promise<void> {
    await Promise.all([
      this.local.remove([
        KEYS.serverConfig,
        KEYS.refreshToken,
        KEYS.authMeta,
        KEYS.tenantPolicy,
      ]),
      this.session.remove([KEYS.accessToken, KEYS.pendingAction]),
    ]);
  }
}
