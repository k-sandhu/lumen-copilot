/**
 * @vitest-environment node
 *
 * Bundle guard for issue #1070 (ADR-0041 §2):
 * The inline chart SVG renderer (`InlineChartBlock.tsx`) and KPI grid renderer
 * (`KpiGridBlock.tsx`) must be lazily code-split so they add ZERO bytes to the
 * eager app entry chunk (or its transitive static import closure) and keep the
 * lazy presentation chunk strictly under the 30 KiB gzip budget.
 */
import { gzipSync } from 'node:zlib';
import { fileURLToPath } from 'node:url';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { build, type Rollup } from 'vite';

const frontendRoot = fileURLToPath(new URL('../../', import.meta.url));
const MAX_LAZY_PRESENTATION_GZIP_BYTES = 30 * 1024;

const PRESENTATION_MARKERS = [
  'components/uiBlocks/InlineChartBlock.tsx',
  'components/uiBlocks/KpiGridBlock.tsx',
] as const;

function moduleIdsOf(chunk: Rollup.OutputChunk): string[] {
  return Object.keys(chunk.modules).map((id) => id.replace(/\\/g, '/'));
}

function presentationMarkersIn(chunk: Rollup.OutputChunk): string[] {
  const ids = moduleIdsOf(chunk);
  return PRESENTATION_MARKERS.filter((m) => ids.some((id) => id.endsWith(m)));
}

describe('evidence-bound chart & KPI renderers stay lazily split under 30 KiB gzip (#1070 / ADR-0041)', () => {
  let chunks: Rollup.OutputChunk[] = [];
  let byFile = new Map<string, Rollup.OutputChunk>();
  let entry: Rollup.OutputChunk | undefined;

  function staticClosureOf(start: string): Rollup.OutputChunk[] {
    const seen = new Set<string>();
    const stack = byFile.has(start) ? [start] : [];
    while (stack.length > 0) {
      const fileName = stack.pop() as string;
      if (seen.has(fileName)) continue;
      seen.add(fileName);
      for (const imported of byFile.get(fileName)?.imports ?? []) stack.push(imported);
    }
    return [...seen].flatMap((f) => byFile.get(f) ?? []);
  }

  beforeAll(async () => {
    const prev = process.env.VITE_ENABLE_DEV_PAGES;
    process.env.VITE_ENABLE_DEV_PAGES = 'false';
    try {
      const result = await build({
        root: frontendRoot,
        mode: 'production',
        logLevel: 'silent',
        build: {
          write: false,
          chunkSizeWarningLimit: 5000,
        },
      });
      const outputs = Array.isArray(result) ? result : [result];
      chunks = outputs
        .flatMap((o) => ('output' in o ? o.output : []))
        .filter((o): o is Rollup.OutputChunk => o.type === 'chunk');
      byFile = new Map(chunks.map((c) => [c.fileName, c]));
      entry = chunks.find((c) => c.isEntry);
    } finally {
      if (prev === undefined) delete process.env.VITE_ENABLE_DEV_PAGES;
      else process.env.VITE_ENABLE_DEV_PAGES = prev;
    }
  }, 180_000);

  afterAll(() => {
    chunks = [];
    byFile = new Map();
    entry = undefined;
  });

  it('adds zero chart/KPI modules to the entry chunk or its static import closure', () => {
    expect(entry).toBeDefined();
    const offenders = staticClosureOf(entry?.fileName ?? '')
      .filter((c) => presentationMarkersIn(c).length > 0)
      .map((c) => `${c.fileName}: ${presentationMarkersIn(c).join(', ')}`);
    expect(offenders).toEqual([]);
  });

  it('emits chart & KPI renderers in a dedicated dynamic chunk under 30 KiB gzip', () => {
    const holders = chunks.filter((c) => presentationMarkersIn(c).length > 0);
    expect(holders.length).toBeGreaterThan(0);

    let totalGzipBytes = 0;
    for (const chunk of holders) {
      expect(chunk.isEntry).toBe(false);
      // Must be reached via dynamic import(), never statically imported by another chunk
      expect(chunks.filter((c) => c.imports.includes(chunk.fileName))).toEqual([]);
      expect(chunks.some((c) => c.dynamicImports.includes(chunk.fileName))).toBe(true);
      totalGzipBytes += gzipSync(Buffer.from(chunk.code, 'utf8')).byteLength;
    }

    expect(totalGzipBytes).toBeLessThanOrEqual(MAX_LAZY_PRESENTATION_GZIP_BYTES);
  });
});
