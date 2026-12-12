/**
 * Frontend platform seam (ADR-0045 §2.2 / §3.1, issue #1117).
 *
 * The single boundary for web vs. native desktop (Tauri v2) runtime detection
 * and runtime-configurable server URLs. No other module in `frontend/src/`
 * should branch on `window.__TAURI__` or `window.__TAURI_INTERNALS__`.
 *
 * Security invariants:
 * - On web builds (`isDesktop() === false`), `getServerConfig()` ALWAYS returns
 *   the build-time `VITE_API_BASE_URL` / `VITE_WS_BASE_URL` defaults so browser
 *   pages cannot be redirected to arbitrary origins at runtime.
 * - On desktop builds (`isDesktop() === true`), `validateServerOrigin` enforces
 *   `https://` by default; loopback `http://localhost` / `http://127.0.0.1` /
 *   `http://[::1]` is allowed only when `allowLocalDev` is explicitly enabled.
 */

export type PlatformKind = 'web' | 'desktop';

export interface ServerConfig {
  /** Versioned REST API base URL (e.g. "/api/v1" or "https://lumen.acme.com/api/v1"). */
  readonly apiBaseUrl: string;
  /** WebSocket base URL (e.g. "/ws" or "wss://lumen.acme.com/ws"). */
  readonly wsBaseUrl: string;
  /** Normalized remote origin (e.g. "https://lumen.acme.com") when set by desktop runtime. */
  readonly serverOrigin?: string;
}

export interface ServerOriginOptions {
  /** Permit loopback plaintext HTTP (`localhost` / `127.0.0.1` / `[::1]`) for local dev. */
  allowLocalDev?: boolean;
}

export interface DesktopBridgeGlobal {
  readonly serverConfig?: Partial<ServerConfig>;
  getServerConfig?: () => Partial<ServerConfig> | null | undefined;
}

export interface PlatformAdapter {
  readonly kind: PlatformKind;
  isDesktop(): boolean;
  getServerConfig(): ServerConfig;
}

interface LumenPlatformWindow extends Window {
  __TAURI_INTERNALS__?: unknown;
  __TAURI__?: unknown;
  __LUMEN_DESKTOP__?: DesktopBridgeGlobal;
}

function readBuildEnv(key: string, fallback: string): string {
  const value = import.meta.env[key as keyof ImportMetaEnv];
  return typeof value === 'string' && value.length > 0 ? value : fallback;
}

const DEFAULT_API_BASE_URL = '/api/v1';
const DEFAULT_WS_BASE_URL = '/ws';

function getBuildTimeServerConfig(): ServerConfig {
  return {
    apiBaseUrl: readBuildEnv('VITE_API_BASE_URL', DEFAULT_API_BASE_URL),
    wsBaseUrl: readBuildEnv('VITE_WS_BASE_URL', DEFAULT_WS_BASE_URL),
  };
}

let desktopOverrideConfig: ServerConfig | null = null;

function getPlatformWindow(): LumenPlatformWindow | undefined {
  return typeof window !== 'undefined' ? (window as LumenPlatformWindow) : undefined;
}

/**
 * Returns true when running inside the Tauri v2 desktop WebView (or a desktop
 * bridge injection in tests), false in standard browser SPA environments.
 */
export function isDesktop(): boolean {
  const win = getPlatformWindow();
  if (!win) return false;
  return Boolean(win.__TAURI_INTERNALS__ || win.__TAURI__ || win.__LUMEN_DESKTOP__);
}

function isLoopbackHost(hostname: string): boolean {
  const lower = hostname.toLowerCase();
  return lower === 'localhost' || lower === '127.0.0.1' || lower === '[::1]' || lower === '::1';
}

/**
 * Validate and normalize a customer-chosen remote server origin (ADR-0045 §3.1).
 *
 * Accepts `https://` origins by default. Loopback `http://` is permitted solely
 * when `options.allowLocalDev === true`. Rejects embedded credentials, paths,
 * queries, fragments, and non-HTTP(S) schemes.
 */
export function validateServerOrigin(origin: string, options: ServerOriginOptions = {}): string {
  const trimmed = origin.trim();
  if (!trimmed) {
    throw new Error('Server URL must be non-empty');
  }

  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error(`Invalid server URL: ${trimmed}`);
  }

  if (parsed.username || parsed.password) {
    throw new Error('Server URL must not contain embedded credentials');
  }
  if (parsed.search || parsed.hash) {
    throw new Error('Server URL must not contain query parameters or fragments');
  }
  if (parsed.pathname !== '/' && parsed.pathname !== '') {
    throw new Error('Server URL must be an origin without a path');
  }

  if (parsed.protocol === 'https:') {
    return parsed.origin;
  }

  if (
    parsed.protocol === 'http:' &&
    options.allowLocalDev === true &&
    isLoopbackHost(parsed.hostname)
  ) {
    return parsed.origin;
  }

  throw new Error(
    parsed.protocol === 'http:'
      ? 'Plaintext HTTP server URLs are only permitted for loopback local development'
      : `Unsupported server URL scheme: ${parsed.protocol}`,
  );
}

/** Derive REST and WebSocket base URLs from a validated remote server origin. */
export function deriveServerConfigFromOrigin(
  origin: string,
  options: ServerOriginOptions = {},
): ServerConfig {
  const normalized = validateServerOrigin(origin, options);
  const wsOrigin = normalized.replace(/^http/, 'ws');
  return {
    apiBaseUrl: `${normalized}/api/v1`,
    wsBaseUrl: `${wsOrigin}/ws`,
    serverOrigin: normalized,
  };
}

function normalizeBridgeConfig(raw: Partial<ServerConfig> | null | undefined): ServerConfig | null {
  if (!raw) return null;
  if (typeof raw.serverOrigin === 'string' && raw.serverOrigin.trim().length > 0) {
    const derived = deriveServerConfigFromOrigin(raw.serverOrigin, {
      allowLocalDev: raw.serverOrigin.startsWith('http://'),
    });
    return {
      apiBaseUrl:
        typeof raw.apiBaseUrl === 'string' && raw.apiBaseUrl.trim().length > 0
          ? raw.apiBaseUrl.replace(/\/+$/, '')
          : derived.apiBaseUrl,
      wsBaseUrl:
        typeof raw.wsBaseUrl === 'string' && raw.wsBaseUrl.trim().length > 0
          ? raw.wsBaseUrl.replace(/\/+$/, '')
          : derived.wsBaseUrl,
      serverOrigin: derived.serverOrigin,
    };
  }
  if (
    typeof raw.apiBaseUrl === 'string' &&
    raw.apiBaseUrl.trim().length > 0 &&
    typeof raw.wsBaseUrl === 'string' &&
    raw.wsBaseUrl.trim().length > 0
  ) {
    return {
      apiBaseUrl: raw.apiBaseUrl.replace(/\/+$/, ''),
      wsBaseUrl: raw.wsBaseUrl.replace(/\/+$/, ''),
    };
  }
  return null;
}

/**
 * Configure the active desktop server config at runtime (from a validated
 * `ServerConfig` or `null` to clear). Has no effect when `isDesktop()` is false.
 */
export function setDesktopServerConfig(config: ServerConfig | null): void {
  if (config === null) {
    desktopOverrideConfig = null;
    return;
  }
  desktopOverrideConfig = {
    apiBaseUrl: config.apiBaseUrl.replace(/\/+$/, ''),
    wsBaseUrl: config.wsBaseUrl.replace(/\/+$/, ''),
    serverOrigin: config.serverOrigin,
  };
}

/**
 * Validate and install a remote server origin for the desktop runtime.
 * Returns the derived `ServerConfig`.
 */
export function configureDesktopServerOrigin(
  origin: string,
  options: ServerOriginOptions = {},
): ServerConfig {
  const derived = deriveServerConfigFromOrigin(origin, options);
  setDesktopServerConfig(derived);
  return derived;
}

/** Reset runtime platform overrides (intended for tests and logout cleanup). */
export function resetPlatformState(): void {
  desktopOverrideConfig = null;
}

/**
 * Resolve the active server configuration for the current runtime.
 *
 * - Web SPA: build-time `VITE_API_BASE_URL` / `VITE_WS_BASE_URL` (immutable).
 * - Desktop: runtime override → host bridge (`window.__LUMEN_DESKTOP__`) →
 *   build-time fallback.
 */
export function getServerConfig(): ServerConfig {
  const fallback = getBuildTimeServerConfig();
  if (!isDesktop()) {
    return fallback;
  }
  if (desktopOverrideConfig !== null) {
    return desktopOverrideConfig;
  }
  const bridge = getPlatformWindow()?.__LUMEN_DESKTOP__;
  if (bridge) {
    const raw =
      typeof bridge.getServerConfig === 'function' ? bridge.getServerConfig() : bridge.serverConfig;
    const normalized = normalizeBridgeConfig(raw);
    if (normalized !== null) {
      return normalized;
    }
  }
  return fallback;
}

/** Return a thin adapter facade for the current runtime surface. */
export function getPlatform(): PlatformAdapter {
  const desktop = isDesktop();
  return {
    kind: desktop ? 'desktop' : 'web',
    isDesktop: () => desktop,
    getServerConfig,
  };
}
