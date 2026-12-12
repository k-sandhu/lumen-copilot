import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  configureDesktopServerOrigin,
  deriveServerConfigFromOrigin,
  getPlatform,
  getServerConfig,
  isDesktop,
  resetPlatformState,
  setDesktopServerConfig,
  validateServerOrigin,
  type DesktopBridgeGlobal,
} from './index';
import {
  API_BASE_URL,
  WS_BASE_URL,
  getApiBaseUrl,
  getHealthBaseUrl,
  getWsBaseUrl,
} from '../api/env';
import { request, requestV2 } from '../api/client';
import { WsClient } from '../api/ws';
import { clearAccessToken, setAccessToken } from '../api/token';

interface MutablePlatformWindow extends Window {
  __TAURI_INTERNALS__?: unknown;
  __TAURI__?: unknown;
  __LUMEN_DESKTOP__?: DesktopBridgeGlobal;
}

function platformWindow(): MutablePlatformWindow {
  return window as MutablePlatformWindow;
}

afterEach(() => {
  resetPlatformState();
  clearAccessToken();
  delete platformWindow().__TAURI_INTERNALS__;
  delete platformWindow().__TAURI__;
  delete platformWindow().__LUMEN_DESKTOP__;
  vi.restoreAllMocks();
});

describe('platform detection & web fallback (AC-3)', () => {
  it('defaults to web runtime and build-time env constants', () => {
    expect(isDesktop()).toBe(false);
    expect(getPlatform().kind).toBe('web');
    expect(getServerConfig()).toEqual({
      apiBaseUrl: API_BASE_URL,
      wsBaseUrl: WS_BASE_URL,
    });
    expect(getApiBaseUrl()).toBe(API_BASE_URL);
    expect(getWsBaseUrl()).toBe(WS_BASE_URL);
    expect(getHealthBaseUrl()).toBe('');
  });

  it('ignores runtime desktop server overrides on web builds', () => {
    setDesktopServerConfig({
      apiBaseUrl: 'https://evil.example.com/api/v1',
      wsBaseUrl: 'wss://evil.example.com/ws',
      serverOrigin: 'https://evil.example.com',
    });

    expect(isDesktop()).toBe(false);
    expect(getServerConfig()).toEqual({
      apiBaseUrl: API_BASE_URL,
      wsBaseUrl: WS_BASE_URL,
    });
    expect(getApiBaseUrl()).toBe(API_BASE_URL);
    expect(getWsBaseUrl()).toBe(WS_BASE_URL);
  });
});

describe('desktop runtime server URL override (AC-3)', () => {
  it('detects Tauri v2 runtime and applies configured remote server origin to REST + WS', async () => {
    platformWindow().__TAURI_INTERNALS__ = { metadata: {} };
    expect(isDesktop()).toBe(true);
    expect(getPlatform().kind).toBe('desktop');

    const cfg = configureDesktopServerOrigin('https://lumen.acme.com/');
    expect(cfg).toEqual({
      apiBaseUrl: 'https://lumen.acme.com/api/v1',
      wsBaseUrl: 'wss://lumen.acme.com/ws',
      serverOrigin: 'https://lumen.acme.com',
    });
    expect(getApiBaseUrl()).toBe('https://lumen.acme.com/api/v1');
    expect(getWsBaseUrl()).toBe('wss://lumen.acme.com/ws');
    expect(getHealthBaseUrl()).toBe('https://lumen.acme.com');

    // Verify client.ts request(), requestV2(), and /health all use the runtime URL.
    const fetchSpy = vi
      .spyOn(globalThis, 'fetch')
      .mockImplementation(async () => new Response(JSON.stringify({ ok: true }), { status: 200 }));

    await request('/collections');
    await request('/health/ready');
    await requestV2('/document-uploads');

    expect(fetchSpy.mock.calls[0]?.[0]).toBe('https://lumen.acme.com/api/v1/collections');
    expect(fetchSpy.mock.calls[1]?.[0]).toBe('https://lumen.acme.com/health/ready');
    expect(fetchSpy.mock.calls[2]?.[0]).toBe('https://lumen.acme.com/api/v2/document-uploads');

    // Verify WsClient resolves handshake URL against the runtime desktop wss:// base.
    setAccessToken('jwt-desktop');
    const createdUrls: string[] = [];
    class FakeWebSocket {
      url: string;
      onopen: (() => void) | null = null;
      onmessage: ((ev: MessageEvent) => void) | null = null;
      onerror: (() => void) | null = null;
      onclose: (() => void) | null = null;
      constructor(url: string) {
        this.url = url;
        createdUrls.push(url);
      }
      close() {}
      send() {}
    }
    vi.stubGlobal('WebSocket', FakeWebSocket);

    const ws = new WsClient({ path: '/chat/stream-1' });
    ws.connect();
    ws.close();

    expect(createdUrls).toEqual(['wss://lumen.acme.com/ws/chat/stream-1?access_token=jwt-desktop']);
    vi.unstubAllGlobals();
  });

  it('reads runtime serverConfig injected via window.__LUMEN_DESKTOP__ bridge', () => {
    platformWindow().__LUMEN_DESKTOP__ = {
      serverConfig: {
        serverOrigin: 'https://corp.lumen.internal:8443',
      },
    };

    expect(isDesktop()).toBe(true);
    expect(getServerConfig()).toEqual({
      apiBaseUrl: 'https://corp.lumen.internal:8443/api/v1',
      wsBaseUrl: 'wss://corp.lumen.internal:8443/ws',
      serverOrigin: 'https://corp.lumen.internal:8443',
    });
  });

  it('falls back to build-time URLs on desktop when no runtime override is set', () => {
    platformWindow().__TAURI__ = {};
    expect(isDesktop()).toBe(true);
    expect(getServerConfig()).toEqual({
      apiBaseUrl: API_BASE_URL,
      wsBaseUrl: WS_BASE_URL,
    });
  });
});

describe('validateServerOrigin & deriveServerConfigFromOrigin', () => {
  it('accepts https origins and rejects plaintext remote HTTP by default', () => {
    expect(validateServerOrigin('https://lumen.acme.com/')).toBe('https://lumen.acme.com');
    expect(() => validateServerOrigin('http://lumen.acme.com')).toThrow(/loopback/i);
    expect(() => validateServerOrigin('http://127.0.0.1:8000')).toThrow(/loopback/i);
  });

  it('permits loopback HTTP only when allowLocalDev is true', () => {
    expect(deriveServerConfigFromOrigin('http://127.0.0.1:8000', { allowLocalDev: true })).toEqual({
      apiBaseUrl: 'http://127.0.0.1:8000/api/v1',
      wsBaseUrl: 'ws://127.0.0.1:8000/ws',
      serverOrigin: 'http://127.0.0.1:8000',
    });
    expect(validateServerOrigin('http://localhost:8000', { allowLocalDev: true })).toBe(
      'http://localhost:8000',
    );
    // Still rejects remote plaintext HTTP even when allowLocalDev is true.
    expect(() =>
      validateServerOrigin('http://remote.acme.com', { allowLocalDev: true }),
    ).toThrow(/loopback/i);
  });

  it('rejects malformed URLs, non-http(s) schemes, credentials, paths, and queries', () => {
    expect(() => validateServerOrigin('')).toThrow();
    expect(() => validateServerOrigin('not-a-url')).toThrow();
    expect(() => validateServerOrigin('javascript:alert(1)')).toThrow();
    expect(() => validateServerOrigin('https://user:pass@lumen.acme.com')).toThrow(/credentials/i);
    expect(() => validateServerOrigin('https://lumen.acme.com/api')).toThrow(/path/i);
    expect(() => validateServerOrigin('https://lumen.acme.com?foo=bar')).toThrow(/query/i);
    expect(() => validateServerOrigin('https://lumen.acme.com#frag')).toThrow(/fragment/i);
  });
});
