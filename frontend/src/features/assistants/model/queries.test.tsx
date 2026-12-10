/**
 * Assistant mutation cache ordering (#587). A rollback re-applies an older
 * version's config to the head, so:
 *   • a detail read issued BEFORE the rollback (and still in flight) must never
 *     land after it and put the pre-rollback head back in the cache;
 *   • the mutation settles only once the detail cache already holds the new head,
 *     so the editor never renders the closed confirm against stale data;
 *   • every cached view of assistants (library, detail, versions, pickers under
 *     `assistantKeys.all`) is invalidated together.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { setAccessToken, clearAccessToken } from '@/api';
import type { Assistant } from '@/api';
import { assistantKeys, useAssistant, useRollbackAssistant } from './queries';

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function head(version: number, instructions: string): Assistant {
  return {
    id: 'a1',
    name: 'Benefits helper',
    description: null,
    instructions,
    model: null,
    knowledgeScope: { collectionIds: [], sourceIds: [], modes: ['company'] },
    toolAllowlist: [],
    autonomyLevel: version === 2 ? 'draft' : 'suggest',
    effectiveAutonomy: version === 2 ? 'draft' : 'suggest',
    owner: 'u1',
    backupOwner: 'u2',
    status: 'published',
    certificationState: 'none',
    featured: false,
    version,
    created_at: '2026-07-01T00:00:00Z',
    updated_at: '2026-07-01T00:00:00Z',
  };
}

function setup() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: 0 } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { client, wrapper };
}

beforeEach(() => setAccessToken('jwt'));
afterEach(() => {
  clearAccessToken();
  vi.restoreAllMocks();
});

describe('useRollbackAssistant — cache ordering (#587)', () => {
  it('a late pre-rollback detail read cannot overwrite the rolled-back head', async () => {
    let rolledBack = false;
    let getCount = 0;
    // The SECOND detail read (a refetch issued before the rollback) is held open
    // and only released — with the stale v2 head — after the rollback settled.
    let releaseStale: (r: Response) => void = () => {};
    vi.spyOn(globalThis, 'fetch').mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (url.includes('/assistants/a1/rollback') && method === 'POST') {
        rolledBack = true;
        return Promise.resolve(
          json({
            id: 'v-3',
            assistant_id: 'a1',
            version: 3,
            config: {},
            author: 'u1',
            notes: null,
            diff_summary: 'rollback to v1',
            created_at: '2026-07-03T00:00:00Z',
          }),
        );
      }
      if (url.match(/\/assistants\/a1$/) && method === 'GET') {
        getCount += 1;
        if (getCount === 2) {
          return new Promise<Response>((resolve) => {
            releaseStale = resolve;
          });
        }
        return Promise.resolve(
          json(rolledBack ? head(3, 'Instructions A (v1).') : head(2, 'Instructions B (v2).')),
        );
      }
      return Promise.resolve(json({ items: [], next_cursor: null }));
    });

    const { client, wrapper } = setup();
    const { result } = renderHook(
      () => ({ detail: useAssistant('a1'), rollback: useRollbackAssistant('a1') }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.detail.data?.version).toBe(2));

    // A detail refetch goes in flight (held) BEFORE the rollback is issued.
    act(() => {
      void result.current.detail.refetch();
    });
    await waitFor(() => expect(getCount).toBe(2));

    let settled: Assistant | undefined;
    await act(async () => {
      await result.current.rollback.mutateAsync({ version: 1 });
      // Read the cache the instant the mutation settles (before act flushes any
      // further work): it must ALREADY hold the new head.
      settled = client.getQueryData<Assistant>(assistantKeys.detail('a1'));
    });
    expect(settled?.version).toBe(3);
    expect(settled?.instructions).toBe('Instructions A (v1).');
    await waitFor(() => expect(result.current.detail.data?.version).toBe(3));

    // The stale read finally completes — it must be discarded, not applied.
    await act(async () => {
      releaseStale(json(head(2, 'Instructions B (v2).')));
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(client.getQueryData<Assistant>(assistantKeys.detail('a1'))?.version).toBe(3);
    expect(result.current.detail.data?.version).toBe(3);
    expect(result.current.detail.data?.autonomyLevel).toBe('suggest');
  });

  it('invalidates every cached assistant view (library, detail, versions, pickers)', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(() =>
      Promise.resolve(
        json({
          id: 'v-3',
          assistant_id: 'a1',
          version: 3,
          config: {},
          author: 'u1',
          notes: null,
          diff_summary: null,
          created_at: '2026-07-03T00:00:00Z',
        }),
      ),
    );
    const { client, wrapper } = setup();
    const keys = [
      assistantKeys.list(),
      assistantKeys.detail('a1'),
      assistantKeys.versions('a1'),
      ['assistants', 'list', 'schedules-picker'],
    ];
    keys.forEach((key) => client.setQueryData<{ seeded: boolean }>(key, { seeded: true }));

    const { result } = renderHook(() => useRollbackAssistant('a1'), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({ version: 1 });
    });

    keys.forEach((key) => expect(client.getQueryState(key)?.isInvalidated).toBe(true));
  });
});
