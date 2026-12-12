/**
 * useSearch (#84) — TanStack Query over the `search` api/ boundary, against a
 * mocked fetch. Asserts: the query is disabled until `q` is non-empty (so the
 * empty/422 path never fires on mount); a submitted query hits GET /search with
 * the trimmed `q`; and the spec-0004 negative categories surface as errors the
 * UI can branch on (401 INV-4, 422 INV-8).
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { setAccessToken, clearAccessToken } from '@/api';
import type { CollectionList, SearchResponse } from '@/api';
import { searchKey, useSearch, useSearchCollections } from './queries';

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}
function problem(status: number, title: string): Response {
  return new Response(JSON.stringify({ type: 'about:blank', title, status }), {
    status,
    headers: { 'Content-Type': 'application/problem+json' },
  });
}

function wrapper() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0, staleTime: 0 } },
  });
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
}

const empty: SearchResponse = { query: 'q', results: [], hidden_count: 0 };

beforeEach(() => setAccessToken('jwt'));
afterEach(() => {
  clearAccessToken();
  vi.restoreAllMocks();
});

describe('searchKey', () => {
  it('trims q and includes filters so distinct queries cache separately', () => {
    expect(searchKey({ q: '  pto  ', source: 'upload' })).toEqual([
      'search',
      'pto',
      null,
      'upload',
      null,
      null,
      null,
    ]);
  });
});

describe('useSearch', () => {
  it('does NOT fetch while q is empty (no 422-on-empty fired from mount)', async () => {
    const spy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(json(empty));
    const { result } = renderHook(() => useSearch({ q: '   ' }), { wrapper: wrapper() });
    // Give any (incorrect) request a tick to fire.
    await new Promise((r) => setTimeout(r, 0));
    expect(spy).not.toHaveBeenCalled();
    expect(result.current.fetchStatus).toBe('idle');
  });

  it('fetches GET /search with the trimmed q once submitted', async () => {
    const spy = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValue(json({ ...empty, query: 'roadmap' }));
    const { result } = renderHook(() => useSearch({ q: '  roadmap  ' }), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    const url = String(spy.mock.calls.at(-1)?.[0]);
    expect(url).toContain('/search');
    expect(url).toContain('q=roadmap');
  });

  it('surfaces a 401 as an error (INV-4)', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(problem(401, 'Unauthorized'));
    const { result } = renderHook(() => useSearch({ q: 'x' }), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toMatchObject({ status: 401 });
  });

  it('surfaces a 422 as an error (INV-8)', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(problem(422, 'Unprocessable Entity'));
    const { result } = renderHook(() => useSearch({ q: 'x' }), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toMatchObject({ status: 422 });
  });

  it('does not auto-retry a failed search even when QueryClient defaults retry: 1 (#347)', async () => {
    const spy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(
        JSON.stringify({
          type: 'about:blank',
          title: 'Service Unavailable',
          status: 503,
          code: 'search_timeout',
          detail: 'Search timed out.',
        }),
        { status: 503, headers: { 'Content-Type': 'application/problem+json' } },
      ),
    );
    const retryingClient = new QueryClient({
      defaultOptions: { queries: { retry: 1, retryDelay: 0, gcTime: 0, staleTime: 0 } },
    });
    const retryingWrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={retryingClient}>{children}</QueryClientProvider>
    );

    const { result } = renderHook(() => useSearch({ q: 'pgvector HNSW index' }), {
      wrapper: retryingWrapper,
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(spy).toHaveBeenCalledTimes(1);
  });

  it('aborts the in-flight search request on query change and unmount (#347)', async () => {
    const signals: AbortSignal[] = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation((_input, init) => {
      const sig = init?.signal;
      if (sig) signals.push(sig);
      return new Promise((_resolve, reject) => {
        sig?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), {
          once: true,
        });
      });
    });

    const { rerender, unmount } = renderHook(({ q }) => useSearch({ q }), {
      initialProps: { q: 'first query' },
      wrapper: wrapper(),
    });
    await waitFor(() => expect(signals).toHaveLength(1));
    expect(signals[0]?.aborted).toBe(false);

    rerender({ q: 'second query' });
    await waitFor(() => expect(signals).toHaveLength(2));
    expect(signals[0]?.aborted).toBe(true);
    expect(signals[1]?.aborted).toBe(false);

    unmount();
    expect(signals[1]?.aborted).toBe(true);
  });
});

describe('useSearchCollections', () => {
  it('loads the caller’s collections from GET /collections for the scope filter', async () => {
    const list: CollectionList = { items: [], next_cursor: null };
    const spy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(json(list));
    const { result } = renderHook(() => useSearchCollections(), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(String(spy.mock.calls.at(-1)?.[0])).toContain('/collections');
    expect(result.current.data?.items).toEqual([]);
  });
});

it('drops previous results when the query clears (#596)', async () => {
  const spy = vi.spyOn(globalThis, 'fetch').mockImplementation(() => Promise.resolve(json(empty)));
  const { result, rerender } = renderHook(({ q }) => useSearch({ q }), {
    initialProps: { q: 'old' },
    wrapper: wrapper(),
  });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  rerender({ q: '   ' });
  expect(result.current.data).toBeUndefined();
  expect(result.current.fetchStatus).toBe('idle');
  expect(spy).toHaveBeenCalledTimes(1);
});
