import type { WatchOptions } from 'vite';

// --- Dev-server file watching (issue #845) ---------------------------------
// In compose, ./frontend is bind-mounted into the Vite container. Native file
// events do not cross that mount from a Windows/macOS host, so Vite has to poll.
// Chokidar's default 100 ms interval is far too aggressive for a slow mount: at
// ~5.7 ms per `stat` (measured on a Windows/OneDrive path) and ~540 watched
// files, one pass outlasts the interval, Vite sat at 60-300% CPU, and every
// module took ~2 s to serve. A 1 s interval keeps save-to-reload latency around
// a second at a tenth of the cost.
//
//   VITE_USE_POLLING   true (default) | false — false uses native events; set it
//                      when the source lives on a native Linux filesystem (WSL2
//                      ext4, a Linux host) or when running `pnpm dev` on the host.
//   VITE_POLL_INTERVAL milliseconds between polls (default 1000). Binary files
//                      (images, fonts) poll at 3x this. Raise it on very slow
//                      mounts.
//
// Chokidar's own CHOKIDAR_USEPOLLING / CHOKIDAR_INTERVAL, if set, override these.
// Docs: README "Local development" + ADR-0005.

export const DEFAULT_POLL_INTERVAL_MS = 1000;
const BINARY_INTERVAL_FACTOR = 3;

// Never watch build or test output, or dependencies. Vite already skips
// node_modules/test-results and its own cache/outDir; listing them explicitly
// keeps the polled set small even if those defaults move.
export const WATCH_IGNORED = [
  '**/node_modules/**',
  '**/dist/**',
  '**/test-results/**',
  '**/playwright-report/**',
  '**/coverage/**',
];

export interface DevWatchEnv {
  VITE_USE_POLLING?: string | undefined;
  VITE_POLL_INTERVAL?: string | undefined;
}

function parsePolling(raw: string | undefined): boolean {
  const value = (raw ?? '').trim().toLowerCase();
  if (value === '' || value === 'true' || value === '1') return true;
  if (value === 'false' || value === '0') return false;
  throw new Error(`VITE_USE_POLLING must be true/false/1/0, got "${raw}"`);
}

function parseInterval(raw: string | undefined): number {
  const value = (raw ?? '').trim();
  if (value === '') return DEFAULT_POLL_INTERVAL_MS;
  if (!/^\d+$/.test(value) || Number(value) <= 0) {
    throw new Error(`VITE_POLL_INTERVAL must be a positive whole number of ms, got "${raw}"`);
  }
  return Number(value);
}

/** The Vite `server.watch` options for the given environment values. */
export function devServerWatchOptions(env: DevWatchEnv): WatchOptions {
  const interval = parseInterval(env.VITE_POLL_INTERVAL);
  if (!parsePolling(env.VITE_USE_POLLING)) {
    return { usePolling: false, ignored: [...WATCH_IGNORED] };
  }
  return {
    usePolling: true,
    interval,
    binaryInterval: interval * BINARY_INTERVAL_FACTOR,
    ignored: [...WATCH_IGNORED],
  };
}
