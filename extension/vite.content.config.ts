import { resolve } from 'node:path';
import { defineConfig, type Plugin } from 'vite';

/**
 * Append a trailing expression statement so `chrome.scripting.executeScript`
 * receives the extracted `ExtractedPageContext` as the script's completion value.
 */
function completionValuePlugin(): Plugin {
  return {
    name: 'lumen-completion-value',
    generateBundle(_options, bundle) {
      for (const item of Object.values(bundle)) {
        if (item.type === 'chunk' && item.fileName === 'pageExtractor.js') {
          item.code = `${item.code.trimEnd()}\nLumenPageExtractor;\n`;
        }
      }
    },
  };
}

/**
 * Separate IIFE build for the on-demand active-tab page extractor so it can be
 * injected cleanly via `chrome.scripting.executeScript` without ES module imports.
 */
export default defineConfig({
  publicDir: false,
  plugins: [completionValuePlugin()],
  build: {
    outDir: 'dist',
    emptyOutDir: false,
    sourcemap: false,
    lib: {
      entry: resolve(__dirname, 'src/content/pageExtractor.ts'),
      name: 'LumenPageExtractor',
      formats: ['iife'],
      fileName: () => 'pageExtractor.js',
    },
  },
});
