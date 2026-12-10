/**
 * @vitest-environment node
 *
 * Dev-server file-watch options (issue #845).
 *
 * Compose bind-mounts ./frontend into the Vite container, where native file
 * events do not cross from a Windows/macOS host, so Vite polls. Chokidar's
 * default 100 ms interval over a slow mount (~5.7 ms per `stat` on a
 * Windows/OneDrive path, ~540 watched files) never finishes a pass before the
 * next one starts: Vite sat at 60-300% CPU and served each module in ~2 s.
 * These tests pin the saner, env-configurable defaults and the wiring into
 * vite.config.ts.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ConfigEnv, UserConfig } from 'vite';
import { devServerWatchOptions } from '../../vite.watch';
import viteConfig from '../../vite.config';

const IGNORED = [
  '**/node_modules/**',
  '**/dist/**',
  '**/test-results/**',
  '**/playwright-report/**',
  '**/coverage/**',
];

describe('devServerWatchOptions', () => {
  it('polls every second by default, binary files less often, and skips build/test output', () => {
    const watch = devServerWatchOptions({});
    expect(watch.usePolling).toBe(true);
    expect(watch.interval).toBe(1000);
    expect(watch.binaryInterval).toBe(3000);
    expect(watch.ignored).toEqual(expect.arrayContaining(IGNORED));
  });

  it('treats blank values as unset', () => {
    const watch = devServerWatchOptions({ VITE_USE_POLLING: ' ', VITE_POLL_INTERVAL: '' });
    expect(watch.usePolling).toBe(true);
    expect(watch.interval).toBe(1000);
  });

  it('takes the poll interval from VITE_POLL_INTERVAL', () => {
    const watch = devServerWatchOptions({ VITE_POLL_INTERVAL: '2500' });
    expect(watch.interval).toBe(2500);
    expect(watch.binaryInterval).toBe(7500);
  });

  it.each(['false', 'FALSE', '0'])('disables polling for VITE_USE_POLLING=%s', (raw) => {
    const watch = devServerWatchOptions({ VITE_USE_POLLING: raw });
    expect(watch.usePolling).toBe(false);
    expect(watch.interval).toBeUndefined();
    expect(watch.binaryInterval).toBeUndefined();
    expect(watch.ignored).toEqual(expect.arrayContaining(IGNORED));
  });

  it.each(['true', '1'])('keeps polling for VITE_USE_POLLING=%s', (raw) => {
    expect(devServerWatchOptions({ VITE_USE_POLLING: raw }).usePolling).toBe(true);
  });

  it.each(['abc', '0', '-5', '1.5', '10ms'])('rejects VITE_POLL_INTERVAL=%s', (raw) => {
    expect(() => devServerWatchOptions({ VITE_POLL_INTERVAL: raw })).toThrow(/VITE_POLL_INTERVAL/);
  });

  it('rejects an unrecognised VITE_USE_POLLING value', () => {
    expect(() => devServerWatchOptions({ VITE_USE_POLLING: 'maybe' })).toThrow(/VITE_USE_POLLING/);
  });
});

describe('vite.config.ts dev-server watch wiring', () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  function resolveServeConfig(): UserConfig {
    const env: ConfigEnv = { command: 'serve', mode: 'development' };
    if (typeof viteConfig !== 'function') throw new Error('vite.config.ts must export a function');
    return viteConfig(env) as UserConfig;
  }

  it('uses the env-driven watch options', () => {
    vi.stubEnv('VITE_USE_POLLING', 'true');
    vi.stubEnv('VITE_POLL_INTERVAL', '1500');
    const watch = resolveServeConfig().server?.watch;
    expect(watch?.usePolling).toBe(true);
    expect(watch?.interval).toBe(1500);
    expect(watch?.ignored).toEqual(expect.arrayContaining(IGNORED));
  });

  it('lets the environment turn polling off', () => {
    vi.stubEnv('VITE_USE_POLLING', 'false');
    expect(resolveServeConfig().server?.watch?.usePolling).toBe(false);
  });
});
