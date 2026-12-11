/**
 * Lazy syntax highlighting (#910).
 *
 * highlight.js (+ lowlight + rehype-highlight) was ~51% of the gzip bytes of the
 * `markdown` chunk every chat/markdown screen downloads, yet rehype-highlight
 * only ever touches a fenced code block that names a language. `MarkdownView`
 * now renders through the sanitize pipeline straight away and pulls the
 * highlighter in with a dynamic `import()` the first time a source contains a
 * language-tagged fence; the code block re-renders once, highlighted.
 *
 * The highlighter module is wrapped in a counting mock that still returns the
 * REAL module, so these tests both count loads and assert real `hljs-*` markup.
 * Module state is shared across the file, so the tests run in order: "never
 * loads" first, then the first load, then the cached path.
 */
import { describe, expect, it, vi } from 'vitest';
import { act, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

const loads = vi.hoisted(() => ({ count: 0 }));
vi.mock('./markdownHighlight', async (importOriginal) => {
  loads.count += 1;
  return importOriginal<typeof import('./markdownHighlight')>();
});

import { MarkdownView } from './markdown';
import { needsSyntaxHighlighting } from './markdownHighlightLoader';

function renderMd(src: string, streaming = false) {
  return render(<MarkdownView streaming={streaming}>{src}</MarkdownView>, {
    wrapper: MemoryRouter,
  });
}

/** Let a pending dynamic import (and the re-render it triggers) settle. */
async function flushAsync(): Promise<void> {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 50));
  });
}

describe('needsSyntaxHighlighting', () => {
  it('is true only for a fence that names a language', () => {
    expect(needsSyntaxHighlighting('```js\nconst x = 1;\n```')).toBe(true);
    expect(needsSyntaxHighlighting('~~~ python\nprint(1)\n~~~')).toBe(true);
    expect(needsSyntaxHighlighting('````ts\nlet a\n````')).toBe(true);
    expect(needsSyntaxHighlighting('- item\n\n  ```sql\n  select 1\n  ```')).toBe(true);
    // Streaming: the info string can arrive before the body.
    expect(needsSyntaxHighlighting('Here:\n\n```py')).toBe(true);
    // rehype-highlight (detect: false) never highlights these, so no load.
    expect(needsSyntaxHighlighting('Plain prose with `inline code`.')).toBe(false);
    expect(needsSyntaxHighlighting('```\nno language\n```')).toBe(false);
    expect(needsSyntaxHighlighting('    indented code block')).toBe(false);
    expect(needsSyntaxHighlighting('')).toBe(false);
  });
});

describe('MarkdownView loads the syntax highlighter lazily (#910)', () => {
  it('never loads the highlighter for markdown without a language-tagged fence', async () => {
    const { container } = renderMd(
      '# Title\n\nSome `inline` code.\n\n```\nuntagged block\n```\n\n    indented\n',
    );
    await flushAsync();
    expect(loads.count).toBe(0);
    // The untagged block still renders as a real, copyable code block.
    expect(container.querySelector('pre code')?.textContent).toContain('untagged block');
    expect(screen.getAllByRole('button', { name: /copy code/i })).toHaveLength(2);
    expect(container.querySelector('[class*="hljs"]')).toBeNull();
  });

  it('renders a tagged block immediately, then highlights it once the highlighter arrives', async () => {
    const { container } = renderMd('```js\nconst answer = 42;\n```');
    // First paint does not wait for the highlighter: the code is already there,
    // as plain text inside a sanitized <pre><code>.
    const code = container.querySelector('pre code');
    expect(code?.textContent).toContain('const answer = 42;');
    expect(container.querySelector('.hljs-keyword')).toBeNull();

    // Generous timeout: the first import transforms highlight.js's grammars in
    // the test runner, which is far slower than a browser fetching one chunk.
    await waitFor(() => expect(container.querySelector('.hljs-keyword')).not.toBeNull(), {
      timeout: 15_000,
    });
    expect(loads.count).toBe(1);
    expect(container.querySelector('.hljs-keyword')?.textContent).toBe('const');
    // The copy affordance and the text are unchanged by highlighting.
    expect(screen.getByRole('button', { name: /copy code/i })).toBeInTheDocument();
    expect(container.querySelector('pre code')?.textContent).toContain('const answer = 42;');
  }, 20_000);

  it('highlights synchronously on later renders (module loaded once, cached)', async () => {
    const { container } = renderMd('```python\ndef f():\n    return 1\n```');
    expect(container.querySelector('.hljs-keyword')).not.toBeNull();
    // The streaming path uses the same highlighter.
    const streamed = renderMd('Intro.\n\n```ts\nlet x = 1;\n```\n\nAfter.', true);
    expect(streamed.container.querySelector('.hljs-keyword')).not.toBeNull();
    await flushAsync();
    expect(loads.count).toBe(1);
  });

  it('keeps sanitizing after highlighting is active (no raw HTML escapes)', () => {
    const { container } = renderMd(
      '```html\n<script>alert(1)</script>\n```\n\nText <img src=x onerror=alert(1)> <script>alert(2)</script>',
    );
    expect(container.querySelector('script')).toBeNull();
    expect(container.querySelector('img')).toBeNull();
    // The script text inside the fence is shown as code, not executed.
    expect(container.querySelector('pre code')?.textContent).toContain('<script>alert(1)</script>');
  });
});
