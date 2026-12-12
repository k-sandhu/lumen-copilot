/**
 * SearchScreen (#84) — the feature root across EVERY state (frontend/AGENTS.md):
 * initial (no query) / loading / error (actionable retry) / empty / success with
 * direct answer + ranked rows + the permission-trim notice. Renders against a
 * mocked fetch so a contract match is an integration match (ADR-0006 Phase 1).
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderWithQuery } from '@/test/renderWithQuery';
import { setAccessToken, clearAccessToken } from '@/api';
import type { CollectionList, SearchResponse, SearchResult } from '@/api';
import { SearchScreen } from './SearchScreen';

// The preview drawer (#375) embeds the shared DocumentPreviewBody, which fetches
// document bytes/text on mount — stub it so drawer tests stay transport-free.
vi.mock('@/components/DocumentPreviewBody', () => ({
  DocumentPreviewBody: () => <div data-testid="preview-body" />,
}));

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}
function problem(status: number, title: string, extra: Record<string, unknown> = {}): Response {
  return new Response(JSON.stringify({ type: 'about:blank', title, status, ...extra }), {
    status,
    headers: { 'Content-Type': 'application/problem+json' },
  });
}

/** The filter sidebar loads the caller's collections on mount (an empty list here). */
const emptyCollections: CollectionList = { items: [], next_cursor: null };

function urlOf(input: RequestInfo | URL): string {
  return typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
}

/**
 * Route `/collections` (the filter sidebar) vs `/search` so the search response
 * under test is never swallowed by the collections fetch. `searchResponse` is the
 * Response (or a factory) the `/search` call resolves to; the factory receives the
 * request URL so a test can assert / honor the server-side filter params (the
 * content-type facet is a server `type` param — spec 0004 INV-3, #118).
 */
function mockSearch(searchResponse: Response | ((url: string) => Response | Promise<Response>)) {
  return vi.spyOn(globalThis, 'fetch').mockImplementation((input) => {
    const url = urlOf(input);
    // The typeahead fires suggest/recent/saved on mount + as you type; route them
    // to FRESH empty responses so they never consume the single `/search` mock
    // Response (a Response body can be read once).
    if (url.includes('/auth/me'))
      return Promise.resolve(
        json({ id: 'u1', email: 'user@acme.test', tenant_id: 't1', roles: ['member'] }),
      );
    if (url.includes('/search/suggest')) return Promise.resolve(json({ suggestions: [] }));
    if (url.includes('/search/recent')) return Promise.resolve(json({ items: [] }));
    if (url.includes('/saved-searches')) return Promise.resolve(json({ items: [] }));
    if (url.includes('/collections')) return Promise.resolve(json(emptyCollections));
    return Promise.resolve(
      typeof searchResponse === 'function' ? searchResponse(url) : searchResponse,
    );
  });
}

const fullResponse: SearchResponse = {
  query: 'pto policy',
  results: [
    {
      id: 'r1',
      title: 'PTO Policy 2026',
      snippet: 'Employees accrue 20 days of paid time off per year.',
      match_spans: [{ start: 0, end: 9 }],
      why_matched: 'semantic + title',
      source: 'upload',
      type: 'document',
      owner: 'Dana Ruiz',
      last_indexed: '2026-06-18T00:00:00Z',
      permission: 'allowed',
    },
  ],
  direct_answer: {
    text: 'You accrue **20 days** of PTO.',
    citations: [{ result_id: 'r1', snippet: 'accrue 20 days' }],
  },
  hidden_count: 3,
};

/** A response spanning two REAL source kinds + content types, for the facet test. */
const multiSourceResponse: SearchResponse = {
  query: 'pricing',
  results: [
    {
      id: 'r1',
      title: 'PTO Policy 2026',
      snippet: 'Employees accrue 20 days of paid time off per year.',
      match_spans: [],
      why_matched: 'title',
      source: 'upload',
      type: 'document',
      owner: 'Dana Ruiz',
      last_indexed: '2026-06-18T00:00:00Z',
      permission: 'allowed',
    },
    {
      id: 'r2',
      title: 'Pricing thread',
      snippet: 'The Q3 change is locked.',
      match_spans: [],
      why_matched: 'body',
      source: 'chat',
      type: 'message',
      owner: 'Marcus Lee',
      last_indexed: '2026-06-10T00:00:00Z',
      permission: 'allowed',
    },
  ],
  hidden_count: 0,
};

async function runSearch(term = 'pto policy') {
  const user = userEvent.setup();
  // The search box is now an accessible combobox; Enter runs the typed query
  // (no separate Search button — choosing a suggestion or pressing Enter submits).
  await user.type(screen.getByRole('combobox'), `${term}{Enter}`);
  return user;
}

beforeEach(() => setAccessToken('jwt'));
afterEach(() => {
  clearAccessToken();
  vi.restoreAllMocks();
});

describe('SearchScreen', () => {
  it('shows the INITIAL prompt with starter queries and zero brochure tiles or eyebrow', async () => {
    mockSearch(json(fullResponse));
    renderWithQuery(<SearchScreen />);
    expect(screen.getByText(/search across your connected sources/i)).toBeInTheDocument();
    expect(screen.getByText(/permission-trimmed/i)).toBeInTheDocument();
    expect(screen.queryByText(/permissioned search/i)).not.toBeInTheDocument();
    expect(document.querySelector('.lc-empty-hero__grid')).toBeNull();
    expect(document.querySelector('.lc-empty-hero__tile')).toBeNull();

    const starter = screen.getByRole('button', { name: 'PTO and leave policy' });
    await userEvent.setup().click(starter);
    expect(await screen.findByRole('article', { name: /PTO Policy 2026/i })).toBeInTheDocument();
  });

  it('renders a LOADING skeleton, then the SUCCESS results', async () => {
    // The `/search` call is deferred; `/collections` resolves immediately so the
    // sidebar never blocks the loading assertion.
    let resolve!: (r: Response) => void;
    const deferred = new Promise<Response>((r) => {
      resolve = r;
    });
    vi.spyOn(globalThis, 'fetch').mockImplementation((input) => {
      const url = urlOf(input);
      if (url.includes('/auth/me'))
        return Promise.resolve(
          json({ id: 'u1', email: 'user@acme.test', tenant_id: 't1', roles: ['member'] }),
        );
      if (url.includes('/search/suggest')) return Promise.resolve(json({ suggestions: [] }));
      if (url.includes('/search/recent')) return Promise.resolve(json({ items: [] }));
      if (url.includes('/saved-searches')) return Promise.resolve(json({ items: [] }));
      if (url.includes('/collections')) return Promise.resolve(json(emptyCollections));
      return deferred;
    });
    renderWithQuery(<SearchScreen />);
    await runSearch();

    expect(await screen.findByLabelText('Searching')).toBeInTheDocument();

    resolve(json(fullResponse));
    expect(await screen.findByRole('article', { name: /PTO Policy 2026/i })).toBeInTheDocument();
  });

  it('renders the cited direct answer + ranked rows + the trim notice on SUCCESS', async () => {
    mockSearch(json(fullResponse));
    renderWithQuery(<SearchScreen />);
    await runSearch();

    // Direct answer (rendered markdown).
    const answer = await screen.findByRole('region', { name: /direct answer/i });
    expect(within(answer).getByText('20 days').tagName).toBe('STRONG');

    // Ranked row with its trust signals.
    const list = screen.getByRole('list', { name: /search results/i });
    expect(within(list).getByRole('heading', { name: 'PTO Policy 2026' })).toBeInTheDocument();
    expect(within(list).getByText(/you have access/i)).toBeInTheDocument();

    // Permission trim notice from hidden_count.
    expect(screen.getByRole('note', { name: /permission trim/i })).toHaveTextContent(
      "3 results hidden — you don't have access",
    );
  });

  it('shows the EMPTY state for a submitted query with no results', async () => {
    mockSearch(
      json({ query: 'no hits here', results: [], hidden_count: 0 } satisfies SearchResponse),
    );
    renderWithQuery(<SearchScreen />);
    await runSearch('no hits here');
    expect(await screen.findByText(/no results for/i)).toBeInTheDocument();
    expect(screen.getByText(/“no hits here”/)).toBeInTheDocument();
  });

  it('shows an actionable ERROR with retry on a 401 (INV-4)', async () => {
    mockSearch(problem(401, 'Unauthorized'));
    renderWithQuery(<SearchScreen />);
    await runSearch();
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(/session expired/i);
    expect(within(alert).getByRole('button', { name: /try again/i })).toBeInTheDocument();
  });

  it('shows an actionable ERROR with retry on a 503 llm_unconfigured', async () => {
    mockSearch(
      problem(503, 'Service Unavailable', {
        code: 'llm_unconfigured',
        detail: 'LLM provider is not configured (OPENROUTER_API_KEY is blank).',
      }),
    );
    renderWithQuery(<SearchScreen />);
    await runSearch();

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(
      /search is temporarily unavailable.*answer service isn’t configured yet/i,
    );
    expect(within(alert).getByRole('button', { name: /try again/i })).toBeInTheDocument();
    expect(screen.queryByText(/OPENROUTER_API_KEY/i)).toBeNull();
  });

  it('shows a rephrase ERROR on a 422 (INV-8)', async () => {
    mockSearch(problem(422, 'Unprocessable Entity'));
    renderWithQuery(<SearchScreen />);
    await runSearch();
    expect(await screen.findByRole('alert')).toHaveTextContent(/couldn’t be understood/i);
  });

  it('retries the search when Try again is clicked', async () => {
    // `/search` fails once (500) then succeeds; `/collections` always resolves.
    let searchCalls = 0;
    const spy = vi.spyOn(globalThis, 'fetch').mockImplementation((input) => {
      const url = urlOf(input);
      if (url.includes('/auth/me'))
        return Promise.resolve(
          json({ id: 'u1', email: 'user@acme.test', tenant_id: 't1', roles: ['member'] }),
        );
      if (url.includes('/search/suggest')) return Promise.resolve(json({ suggestions: [] }));
      if (url.includes('/search/recent')) return Promise.resolve(json({ items: [] }));
      if (url.includes('/saved-searches')) return Promise.resolve(json({ items: [] }));
      if (url.includes('/collections')) return Promise.resolve(json(emptyCollections));
      searchCalls += 1;
      return Promise.resolve(searchCalls === 1 ? problem(500, 'Server Error') : json(fullResponse));
    });
    renderWithQuery(<SearchScreen />);
    const user = await runSearch();

    const alert = await screen.findByRole('alert');
    await user.click(within(alert).getByRole('button', { name: /try again/i }));

    expect(await screen.findByRole('article', { name: /PTO Policy 2026/i })).toBeInTheDocument();
    expect(spy.mock.calls.length).toBeGreaterThanOrEqual(2);
  });

  it('filters the source facet and the result count from the data, never an invented connector', async () => {
    // The content-type facet is a SERVER `type` param (#118): honor it in the mock
    // so the narrowed query returns only the matching rows (the server re-derives
    // results/direct_answer/hidden_count over the narrowed set).
    const spy = mockSearch((url) => {
      const type = new URL(url, 'http://localhost').searchParams.get('type');
      if (!type) return json(multiSourceResponse);
      return json({
        ...multiSourceResponse,
        results: multiSourceResponse.results.filter((r) => r.type === type),
      } satisfies SearchResponse);
    });
    renderWithQuery(<SearchScreen />);
    await runSearch();

    // The filter sidebar shows only the source kinds the contract serves —
    // derived from the data — never Slack/Jira/Tickets/Code/People.
    const filters = await screen.findByRole('navigation', { name: /search filters/i });
    expect(within(filters).getByText('Uploaded documents')).toBeInTheDocument();
    expect(within(filters).getByText('Chat messages')).toBeInTheDocument();
    expect(within(filters).queryByText(/slack|jira|tickets|github|salesforce|people/i)).toBeNull();

    // Narrow to the "message" content type → the server query carries `type=message`
    // and only the chat result remains.
    await userEvent.setup().click(within(filters).getByRole('checkbox', { name: /^message/i }));
    expect(await screen.findByRole('heading', { name: /pricing thread/i })).toBeInTheDocument();
    const list = screen.getByRole('list', { name: /search results/i });
    expect(within(list).queryByRole('heading', { name: /PTO Policy/i })).toBeNull();

    // The narrowing rode the SERVER param, not a client-only filter.
    const typedCall = spy.mock.calls
      .map(([input]) => urlOf(input))
      .some((u) => u.includes('/search') && u.includes('type=message'));
    expect(typedCall).toBe(true);
  });

  it('keeps the answer coherent under a content-type filter — never a visible answer with dropped citations (INV-3, #118)', async () => {
    // A cited answer whose ONLY citation points at the document row. Selecting the
    // "message" content type must NOT leave that answer visible with its citation
    // un-resolvable: the server re-derives the response over the narrowed set, so
    // the chat-only page carries no document-citing answer.
    const citedDocResponse: SearchResponse = {
      query: 'pricing',
      results: multiSourceResponse.results,
      direct_answer: {
        text: 'The PTO policy grants 20 days [1].',
        citations: [{ result_id: 'r1', snippet: 'accrue 20 days' }],
      },
      hidden_count: 0,
    };
    // The server returns ONLY the chat row (and no doc-citing answer) once `type`
    // narrows to "message" — modelling a coherent server re-derivation.
    const narrowedResponse: SearchResponse = {
      query: 'pricing',
      results: multiSourceResponse.results.filter((r) => r.type === 'message'),
      hidden_count: 0,
    };
    mockSearch((url) => {
      const type = new URL(url, 'http://localhost').searchParams.get('type');
      return json(type === 'message' ? narrowedResponse : citedDocResponse);
    });
    renderWithQuery(<SearchScreen />);
    await runSearch('pricing');

    // Baseline: the cited answer is present and its [1] citation resolves.
    const answer = await screen.findByRole('region', { name: /direct answer/i });
    expect(within(answer).getByText(/PTO policy grants/i)).toBeInTheDocument();
    expect(within(answer).getByRole('button', { name: /citation 1/i })).toBeInTheDocument();

    // Narrow to "message": the document row (and its citation) is gone — so the
    // answer must NOT linger with a dropped/literal citation. The server returned
    // no answer for the narrowed set, so the direct-answer region is gone too.
    const filters = await screen.findByRole('navigation', { name: /search filters/i });
    await userEvent.setup().click(within(filters).getByRole('checkbox', { name: /^message/i }));

    expect(await screen.findByRole('heading', { name: /pricing thread/i })).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: /direct answer/i })).toBeNull();
    // No literal "[1]" left dangling in the body either.
    expect(screen.queryByText(/PTO policy grants/i)).toBeNull();
  });

  it('keeps the filter sidebar visible (and clearable) on a filter-empty result', async () => {
    // A scoped query that narrows to zero rows must still show the sidebar so the
    // active scope is visible and resettable — not a bare empty state.
    mockSearch((url) => {
      const source = new URL(url, 'http://localhost').searchParams.get('source');
      // The "upload" source returns nothing for this query; unfiltered returns both
      // source kinds so the "Uploaded documents" facet is available to click.
      if (source === 'upload') return json({ query: 'pricing', results: [], hidden_count: 0 });
      if (source) {
        return json({
          ...multiSourceResponse,
          results: multiSourceResponse.results.filter((r) => r.source === source),
        } satisfies SearchResponse);
      }
      return json(multiSourceResponse);
    });
    renderWithQuery(<SearchScreen />);
    await runSearch('pricing');

    const filters = await screen.findByRole('navigation', { name: /search filters/i });
    await userEvent
      .setup()
      .click(within(filters).getByRole('checkbox', { name: /uploaded documents/i }));

    // Filtered-empty: a status (not the bare "no results for" empty) AND the sidebar
    // is still on screen so the scope can be cleared.
    expect(await screen.findByText(/under the active filters/i)).toBeInTheDocument();
    expect(screen.getByRole('navigation', { name: /search filters/i })).toBeInTheDocument();
    const clear = screen.getByRole('button', { name: /clear filters/i });
    await userEvent.setup().click(clear);

    // Clearing the scope brings the chat result back.
    expect(await screen.findByRole('heading', { name: /pricing thread/i })).toBeInTheDocument();
  });

  it('opens the document preview drawer from a result row and closes on Escape (#375)', async () => {
    const first = fullResponse.results[0] as SearchResult;
    mockSearch(
      json({
        ...fullResponse,
        results: [{ ...first, document_id: 'd1' }],
      } satisfies SearchResponse),
    );
    renderWithQuery(<SearchScreen />);
    const user = await runSearch();

    await user.click(await screen.findByRole('button', { name: 'Open PTO Policy 2026' }));
    const dialog = await screen.findByRole('dialog', { name: /PTO Policy 2026/i });
    expect(within(dialog).getByTestId('preview-body')).toBeInTheDocument();

    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('keeps a result without document_id non-interactive (#375)', async () => {
    mockSearch(json(fullResponse)); // r1 carries no document_id
    renderWithQuery(<SearchScreen />);
    await runSearch();

    expect(await screen.findByRole('article', { name: /PTO Policy 2026/i })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /open pto policy 2026/i })).not.toBeInTheDocument();
  });
});

describe('clearing search (#596)', () => {
  it.each(['empty', 'error', 'success'])('resets %s without a new search', async (state) => {
    const spy = mockSearch(() =>
      state === 'error'
        ? problem(503, 'Unavailable')
        : json(
            state === 'success' ? fullResponse : { query: 'missing', results: [], hidden_count: 0 },
          ),
    );
    renderWithQuery(<SearchScreen />);
    const user = await runSearch('missing');
    if (state === 'error') await screen.findByRole('alert');
    else if (state === 'success') await screen.findByRole('list', { name: 'Search results' });
    else await screen.findByText(/No results for/);
    const calls = () => spy.mock.calls.filter(([input]) => /\/search\?/.test(urlOf(input)));
    await user.clear(screen.getByRole('combobox'));
    expect(screen.getByText(/Search across your connected sources/)).toBeInTheDocument();
    expect(screen.queryByText(/No results for/)).not.toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByRole('list', { name: 'Search results' })).not.toBeInTheDocument();
    await user.keyboard('{Enter}');
    expect(calls()).toHaveLength(1);
  });

  it('ignores a pending response after selection+delete, then searches anew', async () => {
    let resolve!: (r: Response) => void;
    const pending = new Promise<Response>((r) => {
      resolve = r;
    });
    const spy = mockSearch((url) => (url.includes('q=old') ? pending : json(fullResponse)));
    renderWithQuery(<SearchScreen />);
    const user = await runSearch('old');
    await screen.findByLabelText('Searching');
    const oldRequest = spy.mock.calls.find(([input]) => urlOf(input).includes('q=old'));
    const oldSignal = oldRequest?.[1]?.signal;
    await user.click(screen.getByRole('combobox'));
    await user.keyboard('{Control>}a{/Control}{Backspace}');
    expect(screen.getByText(/Search across your connected sources/)).toBeInTheDocument();
    expect(oldSignal?.aborted).toBe(true);
    await act(async () => resolve(json({ query: 'old', results: [], hidden_count: 0 })));
    expect(screen.queryByText(/No results for/)).not.toBeInTheDocument();
    await user.type(screen.getByRole('combobox'), 'pto policy{Enter}');
    expect(await screen.findByRole('list', { name: 'Search results' })).toBeInTheDocument();
  });

  it('clear button restores focus and idle state', async () => {
    mockSearch(() => json(fullResponse));
    renderWithQuery(<SearchScreen />);
    const user = await runSearch();
    await screen.findByRole('list', { name: 'Search results' });
    await user.click(screen.getByRole('button', { name: 'Clear search' }));
    expect(screen.getByRole('combobox')).toHaveFocus();
    expect(screen.getByText(/Search across your connected sources/)).toBeInTheDocument();
  });

  it('does not submit an IME composition Enter', async () => {
    const spy = mockSearch(() => json(fullResponse));
    renderWithQuery(<SearchScreen />);
    const box = screen.getByRole('combobox');
    fireEvent.change(box, { target: { value: '日本' } });
    fireEvent.keyDown(box, { key: 'Enter', isComposing: true, keyCode: 229 });
    expect(spy.mock.calls.filter(([input]) => /\/search\?/.test(urlOf(input)))).toHaveLength(0);
  });
});

// --- Saved searches are discoverable + re-runnable (#385) -------------------

const SAVED_ACME = {
  id: 's1',
  name: 'Acme deals',
  query: 'acme pricing',
  collection_id: 'col-1',
  source: 'upload',
  type: null,
  owner_id: 'u1',
  created_at: '2026-06-18T00:00:00Z',
  updated_at: '2026-06-18T00:00:00Z',
};

/**
 * A stateful saved-searches backend: GET lists `items`, POST appends, DELETE
 * removes — so the list's refresh after each mutation is observable. `/search`
 * resolves to `fullResponse` (or a 500 for the list when `failList` is set).
 */
function mockSavedSearches(opts: { items?: (typeof SAVED_ACME)[]; failListOnce?: boolean } = {}) {
  let items = [...(opts.items ?? [])];
  let failList = opts.failListOnce ?? false;
  return vi.spyOn(globalThis, 'fetch').mockImplementation((input, init) => {
    const url = urlOf(input);
    const method = (init?.method ?? 'GET').toUpperCase();
    if (url.includes('/auth/me'))
      return Promise.resolve(
        json({ id: 'u1', email: 'user@acme.test', tenant_id: 't1', roles: ['member'] }),
      );
    if (url.includes('/search/suggest')) return Promise.resolve(json({ suggestions: [] }));
    if (url.includes('/search/recent')) return Promise.resolve(json({ items: [] }));
    if (url.includes('/saved-searches')) {
      if (method === 'DELETE') {
        const id = url.split('/saved-searches/')[1];
        items = items.filter((s) => s.id !== id);
        return Promise.resolve(new Response(null, { status: 204 }));
      }
      if (method === 'POST') {
        const body = JSON.parse(String(init?.body)) as { name: string; query: string };
        const created = { ...SAVED_ACME, id: 's-new', type: null, ...body };
        items = [created, ...items];
        return Promise.resolve(json(created, 201));
      }
      if (failList) {
        failList = false;
        return Promise.resolve(problem(500, 'Server Error'));
      }
      return Promise.resolve(json({ items, next_cursor: null }));
    }
    if (url.includes('/collections')) {
      return Promise.resolve(
        json({
          items: [
            {
              id: 'col-1',
              name: 'Contracts',
              owner_id: 'u1',
              document_count: 1,
              created_at: '2026-06-18T00:00:00Z',
              updated_at: '2026-06-18T00:00:00Z',
            },
          ],
          next_cursor: null,
        }),
      );
    }
    return Promise.resolve(json(fullResponse));
  });
}

describe('SearchScreen saved searches (#385)', () => {
  it('lists saved searches on the initial screen with their scope', async () => {
    mockSavedSearches({ items: [SAVED_ACME] });
    renderWithQuery(<SearchScreen />);
    const region = await screen.findByRole('region', { name: 'Saved searches' });
    const item = await within(region).findByRole('listitem');
    expect(within(item).getByText('Acme deals')).toBeInTheDocument();
    expect(within(item).getByText(/acme pricing/)).toBeInTheDocument();
    // The recorded filters are visible, with the collection resolved to its name.
    expect(within(item).getByText(/Contracts/)).toBeInTheDocument();
    expect(within(item).getByText(/Uploaded documents/i)).toBeInTheDocument();
  });

  it('runs a saved search — its query AND its recorded filters', async () => {
    const fetchSpy = mockSavedSearches({ items: [SAVED_ACME] });
    const user = userEvent.setup();
    renderWithQuery(<SearchScreen />);
    await user.click(await screen.findByRole('button', { name: 'Run saved search Acme deals' }));
    expect(await screen.findByRole('article', { name: /PTO Policy 2026/i })).toBeInTheDocument();
    const searchUrl = fetchSpy.mock.calls
      .map(([input]) => urlOf(input))
      .find((u) => /\/search\?/.test(u) && !u.includes('/search/'));
    expect(searchUrl).toContain('q=acme+pricing');
    expect(searchUrl).toContain('collection_id=col-1');
    expect(searchUrl).toContain('source=upload');
    expect(screen.getByRole('combobox')).toHaveValue('acme pricing');
  });

  it('deletes a saved search and refreshes the list', async () => {
    const fetchSpy = mockSavedSearches({ items: [SAVED_ACME] });
    const user = userEvent.setup();
    renderWithQuery(<SearchScreen />);
    await user.click(await screen.findByRole('button', { name: 'Delete saved search Acme deals' }));
    const region = screen.getByRole('region', { name: 'Saved searches' });
    expect(await within(region).findByText(/no saved searches yet/i)).toBeInTheDocument();
    expect(
      fetchSpy.mock.calls.some(
        ([input, init]) => urlOf(input).endsWith('/saved-searches/s1') && init?.method === 'DELETE',
      ),
    ).toBe(true);
  });

  it('shows an empty state that explains how to save a search', async () => {
    mockSavedSearches();
    renderWithQuery(<SearchScreen />);
    const region = await screen.findByRole('region', { name: 'Saved searches' });
    expect(await within(region).findByText(/no saved searches yet/i)).toBeInTheDocument();
    expect(within(region).getByText(/save search/i)).toBeInTheDocument();
  });

  it('shows an actionable error with retry when the list fails to load', async () => {
    mockSavedSearches({ items: [SAVED_ACME], failListOnce: true });
    const user = userEvent.setup();
    renderWithQuery(<SearchScreen />);
    const region = await screen.findByRole('region', { name: 'Saved searches' });
    const alert = await within(region).findByRole('alert');
    expect(alert).toHaveTextContent(/couldn’t load saved searches/i);
    await user.click(within(alert).getByRole('button', { name: /retry/i }));
    expect(await within(region).findByText('Acme deals')).toBeInTheDocument();
  });

  it('confirms a save inline and the new search appears in the list', async () => {
    mockSavedSearches();
    renderWithQuery(<SearchScreen />);
    const user = await runSearch();
    await screen.findByRole('article', { name: /PTO Policy 2026/i });
    await user.click(screen.getByRole('button', { name: /save search/i }));
    await user.type(screen.getByRole('textbox', { name: 'Saved search name' }), 'PTO{Enter}');
    expect(await screen.findByText(/Saved “PTO”/)).toBeInTheDocument();

    // Clearing the search returns to the initial screen, where it is listed.
    await user.clear(screen.getByRole('combobox'));
    const region = await screen.findByRole('region', { name: 'Saved searches' });
    expect(await within(region).findByText('PTO')).toBeInTheDocument();
  });
});

describe('SearchScreen timeout and hang recovery (#347)', () => {
  it('shows a clear timeout error with retry on 503 search_timeout and recovers on Try again', async () => {
    let attempts = 0;
    let resolveSecond!: (r: Response) => void;
    const secondAttempt = new Promise<Response>((r) => {
      resolveSecond = r;
    });
    mockSearch(() => {
      attempts += 1;
      if (attempts === 1) {
        return problem(503, 'Service Unavailable', {
          code: 'search_timeout',
          detail: 'Search timed out before completing. Please try again.',
        });
      }
      return secondAttempt;
    });

    renderWithQuery(<SearchScreen />);
    const user = await runSearch('pgvector HNSW index');

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(/search timed out/i);

    // Clicking Try again transitions back to Searching instead of staying on the stale error.
    await user.click(within(alert).getByRole('button', { name: /try again/i }));
    expect(await screen.findByLabelText('Searching')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();

    resolveSecond(json(fullResponse));
    expect(await screen.findByRole('article', { name: /PTO Policy 2026/i })).toBeInTheDocument();
  });

  it('re-submitting the same query via Enter retries after a timeout error', async () => {
    let attempts = 0;
    mockSearch(() => {
      attempts += 1;
      return attempts === 1
        ? problem(503, 'Service Unavailable', { code: 'search_timeout' })
        : json(fullResponse);
    });

    renderWithQuery(<SearchScreen />);
    const user = await runSearch('pgvector HNSW index');

    await screen.findByRole('alert');
    await user.click(screen.getByRole('combobox'));
    await user.keyboard('{Enter}');

    expect(await screen.findByRole('article', { name: /PTO Policy 2026/i })).toBeInTheDocument();
    expect(attempts).toBe(2);
  });

  it('cancels an in-flight search from the Searching state, aborts fetch, and preserves draft text', async () => {
    let searchSignal: AbortSignal | undefined;
    vi.spyOn(globalThis, 'fetch').mockImplementation((input, init) => {
      const url = urlOf(input);
      if (url.includes('/auth/me'))
        return Promise.resolve(
          json({ id: 'u1', email: 'user@acme.test', tenant_id: 't1', roles: ['member'] }),
        );
      if (url.includes('/search/suggest')) return Promise.resolve(json({ suggestions: [] }));
      if (url.includes('/search/recent')) return Promise.resolve(json({ items: [] }));
      if (url.includes('/saved-searches')) return Promise.resolve(json({ items: [] }));
      if (url.includes('/collections')) return Promise.resolve(json(emptyCollections));
      searchSignal = init?.signal ?? undefined;
      return new Promise<Response>((_resolve, reject) => {
        searchSignal?.addEventListener(
          'abort',
          () => reject(new DOMException('Aborted', 'AbortError')),
          { once: true },
        );
      });
    });

    renderWithQuery(<SearchScreen />);
    const user = await runSearch('pgvector HNSW index');

    const loading = await screen.findByLabelText('Searching');
    await user.click(within(loading).getByRole('button', { name: /cancel search/i }));

    expect(searchSignal?.aborted).toBe(true);
    expect(screen.queryByLabelText('Searching')).not.toBeInTheDocument();
    expect(screen.getByRole('combobox')).toHaveValue('pgvector HNSW index');
  });

  it('allows submitting a replacement query while a slow search is in flight and aborts the stale one', async () => {
    let firstSignal: AbortSignal | undefined;
    vi.spyOn(globalThis, 'fetch').mockImplementation((input, init) => {
      const url = urlOf(input);
      if (url.includes('/auth/me'))
        return Promise.resolve(
          json({ id: 'u1', email: 'user@acme.test', tenant_id: 't1', roles: ['member'] }),
        );
      if (url.includes('/search/suggest')) return Promise.resolve(json({ suggestions: [] }));
      if (url.includes('/search/recent')) return Promise.resolve(json({ items: [] }));
      if (url.includes('/saved-searches')) return Promise.resolve(json({ items: [] }));
      if (url.includes('/collections')) return Promise.resolve(json(emptyCollections));
      if (url.includes('q=slow+query')) {
        firstSignal = init?.signal ?? undefined;
        return new Promise<Response>((_resolve, reject) => {
          firstSignal?.addEventListener(
            'abort',
            () => reject(new DOMException('Aborted', 'AbortError')),
            { once: true },
          );
        });
      }
      return Promise.resolve(json(fullResponse));
    });

    renderWithQuery(<SearchScreen />);
    const user = await runSearch('slow query');
    await screen.findByLabelText('Searching');

    const box = screen.getByRole('combobox');
    await user.clear(box);
    await user.type(box, 'pto policy');
    const searchBtn = screen.getByRole('button', { name: /^Search$/ });
    expect(searchBtn).toBeEnabled();
    await user.click(searchBtn);

    expect(firstSignal?.aborted).toBe(true);
    expect(await screen.findByRole('article', { name: /PTO Policy 2026/i })).toBeInTheDocument();
  });
});
