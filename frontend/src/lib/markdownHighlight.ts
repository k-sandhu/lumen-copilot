/**
 * The syntax-highlighting half of the markdown pipeline (#910), split out so it
 * is only ever reached through a dynamic `import()` (see
 * `markdownHighlightLoader.ts`). highlight.js + lowlight + rehype-highlight were
 * ~51% of the gzip bytes of the `markdown` chunk, and they are only needed once
 * a rendered source contains a language-tagged code fence.
 *
 * The theme lives here too, so it loads with the highlighter that emits the
 * `hljs-*` classes it styles. It must never be imported from `main.tsx` or any
 * other statically-reached module (FE-9): that would pull this chunk onto the
 * first-paint path again (`buildguards/chat-pipeline-not-in-entry.test.ts`).
 */
import rehypeHighlight from 'rehype-highlight';
import type { Options } from 'react-markdown';
import 'highlight.js/styles/github-dark.css';

/** One entry of react-markdown's `rehypePlugins` list. */
export type Highlighter = NonNullable<Options['rehypePlugins']>[number];

/**
 * The rehype plugin entry. `detect: false` (rehype-highlight's default, pinned
 * here on purpose) means only fences that NAME a language are highlighted —
 * the exact condition `needsSyntaxHighlighting` uses to decide whether to load
 * this module at all. Turning detection on would require loading it for every
 * code block.
 *
 * (This module must keep real code, not just a re-export: Rollup folds an
 * empty dynamic-import target into its importer's chunk, which would make the
 * highlighter a STATIC dependency of the markdown renderer again.)
 */
export const highlightPlugin: Highlighter = [rehypeHighlight, { detect: false }];
