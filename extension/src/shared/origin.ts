import type { ServerConfig } from './types';

export interface ServerOriginOptions {
  /** Permit loopback plaintext HTTP (`localhost` / `127.0.0.1` / `[::1]`) for local dev. */
  allowLocalDev?: boolean;
}

export function isLoopbackHost(hostname: string): boolean {
  const lower = hostname.toLowerCase();
  return lower === 'localhost' || lower === '127.0.0.1' || lower === '[::1]' || lower === '::1';
}

/**
 * Validate and normalize a customer-chosen remote Lumen server origin.
 *
 * Mirrors `frontend/src/platform/index.ts` (ADR-0045 §3.1):
 * - Accepts `https://` origins by default.
 * - Accepts loopback `http://` ONLY when `options.allowLocalDev === true`.
 * - Rejects embedded credentials, paths, query parameters, fragments, and non-HTTP(S) schemes.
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

/** Derive versioned REST and WebSocket base URLs from a validated server origin. */
export function deriveServerConfig(
  origin: string,
  options: ServerOriginOptions = {},
): ServerConfig {
  const normalized = validateServerOrigin(origin, options);
  const wsOrigin = normalized.replace(/^http/, 'ws');
  return {
    serverOrigin: normalized,
    apiBaseUrl: `${normalized}/api/v1`,
    wsBaseUrl: `${wsOrigin}/ws`,
    allowLocalDev: Boolean(options.allowLocalDev && normalized.startsWith('http://')),
  };
}

/** Return true only for safe http(s) URLs suitable for opening from clickable citations. */
export function isSafeExternalUrl(rawUrl: string): boolean {
  try {
    const parsed = new URL(rawUrl);
    return parsed.protocol === 'https:' || parsed.protocol === 'http:';
  } catch {
    return false;
  }
}

/** Build a safe link to open a Lumen corpus document in the configured web app. */
export function buildDocumentAppUrl(serverOrigin: string, documentId: string): string | null {
  if (!/^[0-9a-fA-F-]{16,64}$/.test(documentId)) {
    return null;
  }
  try {
    const parsed = new URL(serverOrigin);
    if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
      return null;
    }
    return `${parsed.origin}/documents/${encodeURIComponent(documentId)}`;
  } catch {
    return null;
  }
}
