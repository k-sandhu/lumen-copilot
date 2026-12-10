/**
 * @vitest-environment node
 *
 * Bundle guard for issue #911: the `@/api` barrel must tree-shake.
 *
 * Almost every screen — including the app shell in the entry chunk — imports
 * from the `@/api` barrel. Rollup can only drop a barrel member the importer
 * does not use when that member's module has no top-level side effects. A bare
 * module-scope `new X()` (or any call) counts as a possible side effect, so one
 * such line silently drags its whole module into EVERY chunk that touches the
 * barrel. That is exactly how the direct-upload manager
 * (`api/documentUploads.ts`, ~4.4 kB gzip, used only by the Documents upload
 * flow) ended up in the entry chunk on every first paint.
 *
 * This bundles a tiny probe that imports ONE symbol (`request`) from the barrel
 * and asserts that only `request`'s own dependency graph survives. It is a
 * scoped build of a handful of modules (not the whole app), so it stays fast.
 * If it fails: annotate the module-scope construction `/* @__PURE__ *\/`, or
 * construct it lazily on first use.
 */
import { describe, expect, it } from 'vitest';
import { build, type Rollup } from 'vite';
import { fileURLToPath } from 'node:url';

const frontendRoot = fileURLToPath(new URL('../../', import.meta.url));
const srcDir = fileURLToPath(new URL('../', import.meta.url));

const PROBE_ID = '\0barrel-probe';

/** Bundle `source` as the sole entry and return the app-source modules kept. */
async function retainedAppModules(source: string): Promise<string[]> {
  const result = await build({
    configFile: false,
    root: frontendRoot,
    mode: 'production',
    logLevel: 'silent',
    resolve: { alias: { '@': srcDir } },
    plugins: [
      {
        name: 'barrel-probe',
        resolveId: (id) => (id === 'virtual:barrel-probe' ? PROBE_ID : null),
        load: (id) => (id === PROBE_ID ? source : null),
      },
    ],
    build: {
      write: false,
      minify: false,
      modulePreload: false,
      rollupOptions: { input: 'virtual:barrel-probe' },
    },
  });
  const outputs = Array.isArray(result) ? result : [result];
  const chunks = outputs
    .flatMap((o) => ('output' in o ? o.output : []))
    .filter((o): o is Rollup.OutputChunk => o.type === 'chunk');
  return chunks
    .flatMap((c) =>
      Object.entries(c.modules)
        // A module whose every export was shaken away still appears with an
        // empty rendering; only modules that contribute code count as retained.
        .filter(([, m]) => m.renderedLength > 0)
        .map(([id]) => id.replace(/\\/g, '/')),
    )
    .filter((id) => id.includes('/src/'))
    .map((id) => id.slice(id.lastIndexOf('/src/') + 1))
    .sort();
}

describe('@/api barrel tree-shakes (#911)', () => {
  it('importing only `request` does not retain the direct-upload manager', async () => {
    const kept = await retainedAppModules(
      "import { request } from '@/api';\nglobalThis.__probe = request;\n",
    );
    // Non-vacuity: the probe really went through the barrel and kept `request`.
    expect(kept).toContain('src/api/client.ts');
    // The regression: a side-effectful singleton pinned this module (and its
    // S3 multipart machinery) into every chunk that imports the barrel.
    expect(kept).not.toContain('src/api/documentUploads.ts');
  }, 120_000);

  it('still bundles the upload manager when something actually uses it', async () => {
    // The pure annotation must only let Rollup DROP an unused singleton — a
    // consumer of `documentUploadManager` still gets the real module.
    const kept = await retainedAppModules(
      "import { documentUploadManager } from '@/api';\nglobalThis.__probe = documentUploadManager;\n",
    );
    expect(kept).toContain('src/api/documentUploads.ts');
  }, 120_000);
});
