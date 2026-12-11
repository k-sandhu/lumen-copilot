/**
 * #388 — "first API request per page load returns 503, masked by client retry".
 *
 * Root cause (see the issue thread): the duplicate is React StrictMode's
 * development-only mount → unmount → remount. TanStack Query aborts an in-flight
 * fetch whose queryFn consumed the AbortSignal when the last observer leaves, so
 * the simulated unmount CANCELS the first GET /auth/me and the remount issues a
 * fresh one. Nothing failed on the server and nothing was retried; production
 * builds never double-mount. These tests pin both halves so a real regression
 * (a genuine duplicate in a production-shaped mount, or a failed response
 * quietly absorbed by the retry policy) cannot hide behind the dev artefact.
 */
import { StrictMode, type ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { clearAccessToken, setAccessToken } from '@/api/token';
import { queryClient as appQueryClient } from '@/queryClient';
import { useCurrentUser } from './queries';

const ME = {
  id: 'u-1',
  email: 'ada@example.com',
  tenant_id: 't-1',
  tenant_name: 'Northstar',
  roles: ['member'],
  created_at: '2026-01-01T00:00:00Z',
  logo_url: null,
  avatar_url: null,
};

interface Sent {
  url: string;
  signal: AbortSignal | undefined;
  settled: 'pending' | 'response' | 'aborted';
}

/** A fetch stub that answers /auth/me after a tick and honours aborts. */
function installFetch(): Sent[] {
  const sent: Sent[] = [];
  vi.stubGlobal(
    'fetch',
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const entry: Sent = {
        url: String(input),
        signal: init?.signal ?? undefined,
        settled: 'pending',
      };
      sent.push(entry);
      return new Promise<Response>((resolve, reject) => {
        const timer = setTimeout(() => {
          entry.settled = 'response';
          resolve(
            new Response(JSON.stringify(ME), {
              status: 200,
              headers: { 'Content-Type': 'application/json' },
            }),
          );
        }, 10);
        entry.signal?.addEventListener('abort', () => {
          clearTimeout(timer);
          entry.settled = 'aborted';
          reject(new DOMException('The operation was aborted.', 'AbortError'));
        });
      });
    }),
  );
  return sent;
}

let observed: { failureCount: number; isError: boolean } = { failureCount: 0, isError: false };

function Probe() {
  const me = useCurrentUser();
  observed = { failureCount: me.failureCount, isError: me.isError };
  return <p>{me.data ? `signed in as ${me.data.email}` : 'loading'}</p>;
}

function mount(wrap: (node: ReactNode) => ReactNode) {
  // The app's real query defaults (retry: 1 + backoff), on a fresh cache.
  const client = new QueryClient({ defaultOptions: appQueryClient.getDefaultOptions() });
  render(wrap(<QueryClientProvider client={client}>{<Probe />}</QueryClientProvider>));
}

const meRequests = (sent: Sent[]) => sent.filter((s) => s.url.endsWith('/auth/me'));

beforeEach(() => {
  observed = { failureCount: 0, isError: false };
  setAccessToken('access-token');
});

afterEach(() => {
  clearAccessToken();
  vi.unstubAllGlobals();
});

describe('GET /auth/me on page load (#388)', () => {
  it('sends exactly one request in a production-shaped (non-StrictMode) mount', async () => {
    const sent = installFetch();
    mount((node) => node);

    await screen.findByText('signed in as ada@example.com');
    expect(meRequests(sent)).toHaveLength(1);
    expect(meRequests(sent)[0]?.settled).toBe('response');
    expect(observed.failureCount).toBe(0);
  });

  it('under dev StrictMode the extra request is a client abort, never a failure absorbed by retry', async () => {
    const sent = installFetch();
    mount((node) => <StrictMode>{node}</StrictMode>);

    await screen.findByText('signed in as ada@example.com');
    const me = meRequests(sent);
    // The simulated unmount cancels the first request before any response…
    expect(me.map((r) => r.settled)).toEqual(['aborted', 'response']);
    // …so the second is a remount refetch, not the retry policy: the query never
    // saw a failure, and only one response was ever produced.
    expect(observed.failureCount).toBe(0);
    expect(observed.isError).toBe(false);
    await waitFor(() => expect(me.filter((r) => r.settled === 'response')).toHaveLength(1));
  });
});
