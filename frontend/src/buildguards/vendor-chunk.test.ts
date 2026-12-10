/**
 * @vitest-environment node
 *
 * Bundle guard for issue #912: stable first-paint third-party code lives in a
 * long-cacheable `vendor` chunk, not in the entry chunk.
 *
 * The entry chunk's content hash changes on EVERY app-source edit. While
 * react-router (+ @remix-run/router), TanStack Query, zustand and the Radix
 * tooltip stack (+ @floating-ui) were bundled into it, each deploy made
 * returning users re-download ~49 kB gzip of unchanged library code (measured:
 * 70.46 kB → 20.91 kB re-downloaded after an app-only edit once split).
 *
 * The `vendor` group in vite.config.ts is an explicit ALLOWLIST of packages that
 * are on the first-paint path anyway. A manual chunk is fetched as a unit, so a
 * lazy-only package in it would be dragged onto first paint — the guard pins
 * that the lazy-only Radix ScrollArea (and the markdown pipeline) stay out.
 */
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { build, type Rollup } from 'vite';
import { fileURLToPath } from 'node:url';

const frontendRoot = fileURLToPath(new URL('../../', import.meta.url));

/** Packages that must ship in the `vendor` chunk (first-paint, rarely change). */
const VENDOR_PACKAGES = [
  'react-router',
  'react-router-dom',
  '@remix-run/router',
  '@tanstack/react-query',
  '@tanstack/query-core',
  'zustand',
  '@radix-ui/react-tooltip',
  '@floating-ui/dom',
] as const;

/** Lazy-only packages that must NOT be pulled onto first paint via `vendor`. */
const LAZY_ONLY_PACKAGES = [
  '@radix-ui/react-scroll-area',
  'react-markdown',
  'highlight.js',
  'micromark',
] as const;

/** `node_modules/<pkg>` names present in a chunk (pnpm-path aware). */
function packagesIn(chunk: Rollup.OutputChunk): Set<string> {
  const names = new Set<string>();
  for (const raw of Object.keys(chunk.modules)) {
    const id = raw.replace(/\\/g, '/');
    const at = id.lastIndexOf('node_modules/');
    if (at < 0) continue;
    const parts = id.slice(at + 'node_modules/'.length).split('/');
    names.add(parts[0]?.startsWith('@') ? `${parts[0]}/${parts[1]}` : (parts[0] ?? ''));
  }
  return names;
}

describe('first-paint libraries live in a cacheable vendor chunk (#912)', () => {
  let chunks: Rollup.OutputChunk[] = [];
  let entry: Rollup.OutputChunk | undefined;
  let vendor: Rollup.OutputChunk | undefined;

  beforeAll(async () => {
    const prev = process.env.VITE_ENABLE_DEV_PAGES;
    process.env.VITE_ENABLE_DEV_PAGES = 'false';
    try {
      const result = await build({
        root: frontendRoot,
        mode: 'production',
        logLevel: 'silent',
        build: { write: false, chunkSizeWarningLimit: 5000 },
      });
      const outputs = Array.isArray(result) ? result : [result];
      chunks = outputs
        .flatMap((o) => ('output' in o ? o.output : []))
        .filter((o): o is Rollup.OutputChunk => o.type === 'chunk');
      entry = chunks.find((c) => c.isEntry);
      vendor = chunks.find((c) => c.name === 'vendor');
    } finally {
      if (prev === undefined) delete process.env.VITE_ENABLE_DEV_PAGES;
      else process.env.VITE_ENABLE_DEV_PAGES = prev;
    }
  }, 180_000);

  afterAll(() => {
    chunks = [];
    entry = undefined;
    vendor = undefined;
  });

  it('the entry chunk carries none of the vendor libraries', () => {
    expect(entry).toBeDefined();
    const inEntry = entry ? packagesIn(entry) : new Set<string>();
    expect(VENDOR_PACKAGES.filter((p) => inEntry.has(p))).toEqual([]);
  });

  it('a single `vendor` chunk holds them and the entry imports it statically', () => {
    expect(vendor).toBeDefined();
    const inVendor = vendor ? packagesIn(vendor) : new Set<string>();
    expect(VENDOR_PACKAGES.filter((p) => !inVendor.has(p))).toEqual([]);
    expect(vendor?.isEntry).toBe(false);
    expect(entry?.imports).toContain(vendor?.fileName);
  });

  it('the vendor chunk drags no lazy-only package or app source onto first paint', () => {
    const inVendor = vendor ? packagesIn(vendor) : new Set<string>();
    expect(LAZY_ONLY_PACKAGES.filter((p) => inVendor.has(p))).toEqual([]);
    const appModules = Object.keys(vendor?.modules ?? {}).filter(
      (id) => !id.replace(/\\/g, '/').includes('node_modules/'),
    );
    // Rollup's own virtual helpers (e.g. commonjsHelpers) start with \0; app
    // source would be a real path under src/.
    expect(appModules.filter((id) => id.replace(/\\/g, '/').includes('/src/'))).toEqual([]);
    // Non-vacuity: the lazy-only ScrollArea still exists, in a lazy chunk.
    const scrollArea = chunks.find((c) => packagesIn(c).has('@radix-ui/react-scroll-area'));
    expect(scrollArea).toBeDefined();
    expect(scrollArea?.isEntry).toBe(false);
  });
});
