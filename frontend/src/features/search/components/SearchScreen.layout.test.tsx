/**
 * SearchScreen narrow-viewport layout (#364). On a 390px viewport the results
 * pane grew to ~1024px (its max-w-5xl clamp) and clipped the direct answer,
 * evidence chips and source inspector: the shared ScrollArea let its content
 * wrapper size itself to `min-width: fit-content`, so any wide child stretched
 * the whole pane. The search results pane is a vertical reading pane, so it
 * must not scroll horizontally, and long unbroken tokens in answer / snippet
 * text must wrap instead of widening their card.
 *
 * jsdom has no layout engine, so this pins the mechanism (the computed scroll
 * axes of the Radix viewport + the wrapping classes); the real-browser width
 * measurement lives in `tests/e2e/mobile-search.spec.ts`.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderWithQuery } from '@/test/renderWithQuery';
import { clearAccessToken, setAccessToken } from '@/api';
import type { SearchResponse } from '@/api';
import { SearchScreen } from './SearchScreen';

vi.mock('@/components/DocumentPreviewBody', () => ({
  DocumentPreviewBody: () => <div data-testid="preview-body" />,
}));

const LONG_TOKEN = `https://example.test/${'very-long-unbroken-path-segment-'.repeat(12)}`;

const response: SearchResponse = {
  query: 'hnsw',
  results: [
    {
      id: 'r1',
      title: '0000-_ pgvector.txt',
      snippet: `HNSW builds a multilayer graph. See ${LONG_TOKEN}`,
      match_spans: [],
      why_matched: 'semantic',
      source: 'upload',
      type: 'document',
      owner: 'Dana Ruiz',
      last_indexed: '2026-06-18T00:00:00Z',
      permission: 'allowed',
    },
  ],
  direct_answer: {
    text: `HNSW is an index type that creates a multilayer graph. Details: ${LONG_TOKEN}`,
    citations: [{ result_id: 'r1', snippet: 'multilayer graph' }],
  },
  hidden_count: 0,
};

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  });
}

beforeEach(() => {
  setAccessToken('jwt');
  vi.spyOn(globalThis, 'fetch').mockImplementation((input) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
    if (url.includes('/auth/me'))
      return Promise.resolve(
        json({ id: 'u1', email: 'user@acme.test', tenant_id: 't1', roles: ['member'] }),
      );
    if (url.includes('/search/suggest')) return Promise.resolve(json({ suggestions: [] }));
    if (url.includes('/search/recent')) return Promise.resolve(json({ items: [] }));
    if (url.includes('/saved-searches')) return Promise.resolve(json({ items: [] }));
    if (url.includes('/collections'))
      return Promise.resolve(json({ items: [], next_cursor: null }));
    return Promise.resolve(json(response));
  });
});
afterEach(() => {
  clearAccessToken();
  vi.restoreAllMocks();
});

describe('SearchScreen narrow-viewport layout (#364)', () => {
  it('the results pane never scrolls (or stretches) horizontally', async () => {
    renderWithQuery(<SearchScreen />);
    await userEvent.setup().type(screen.getByRole('combobox'), 'hnsw{Enter}');
    const list = await screen.findByRole('list', { name: 'Search results' });

    const viewport = list.closest<HTMLElement>('[data-radix-scroll-area-viewport]');
    expect(viewport).not.toBeNull();
    expect(viewport!.style.overflowX).toBe('hidden');
    const content = viewport!.querySelector<HTMLElement>('[data-radix-scroll-area-content]');
    expect(content!.style.minWidth).toBe('');
  });

  it('long unbroken tokens in the answer and snippets wrap inside their card', async () => {
    renderWithQuery(<SearchScreen />);
    await userEvent.setup().type(screen.getByRole('combobox'), 'hnsw{Enter}');
    const answer = await screen.findByRole('region', { name: /direct answer/i });
    // `overflow-wrap` inherits, so the class on the answer card covers its body
    // AND the source inspector opened from a citation chip.
    expect(answer).toHaveClass('break-words');
    await userEvent.setup().click(within(answer).getByRole('button', { name: /^Citation 1:/ }));
    const passage = within(answer).getByText('multilayer graph', { selector: 'mark' });
    expect(passage.closest('.break-words')).toBe(answer);

    const row = screen.getByRole('article', { name: /pgvector/ });
    const snippet = within(row)
      .getByText(/builds a multilayer graph/)
      .closest('p');
    expect(snippet).toHaveClass('break-words');
  });
});
