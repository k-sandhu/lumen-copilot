import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { clearAccessToken, setAccessToken } from '@/api';
import { PrincipalLifecycle } from '@/features/auth';
import { DocumentOpenPage } from './DocumentOpenPage';

const docId = '0c991ed8-635c-4f29-8658-63007ceaa3b6';
const filename = 'Account A private file';
const document = { id: docId, status: 'ready', filename, mime_type: 'text/plain' };
const accessBody = {
  url: 'https://fixture.invalid/private-capability',
  filename,
  mime_type: 'text/plain',
  size_bytes: 10,
  expires_at: '2026-12-12T00:00:00Z',
  purpose: 'download',
  supports_byte_ranges: false,
};

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const view = render(
    <QueryClientProvider client={client}>
      <PrincipalLifecycle>
        <MemoryRouter
          initialEntries={[`/documents/${docId}`]}
          future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
        >
          <Routes>
            <Route path="/documents/:documentId" element={<DocumentOpenPage />} />
          </Routes>
        </MemoryRouter>
      </PrincipalLifecycle>
    </QueryClientProvider>,
  );
  return { ...view, client };
}

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function deferredResponse() {
  let finish: (response: Response) => void = () => {
    throw new Error('Promise not established');
  };
  const response = new Promise<Response>((resolve) => {
    finish = resolve;
  });
  return { response, finish };
}

beforeEach(() => setAccessToken('account-a'));
afterEach(() => {
  cleanup();
  clearAccessToken();
  vi.restoreAllMocks();
});

describe('opening a document from Home', () => {
  it.each([
    [200, { ...document, status: 'pending' }],
    [404, { detail: filename }],
  ])(
    'does not share a preview or filename on a non-ready or denied response (%s)',
    async (status, result) => {
      const read = vi.spyOn(globalThis, 'fetch').mockResolvedValue(json(result, status));
      mount();
      expect(await screen.findByText('This file isn’t available.')).toBeVisible();
      expect(screen.queryByText(filename)).not.toBeInTheDocument();
      expect(screen.queryByText('Extracted text preview')).not.toBeInTheDocument();
      expect(read).toHaveBeenCalledOnce();
      expect(read).toHaveBeenCalledWith(
        expect.stringMatching(new RegExp(`/documents/${docId}$`)),
        expect.objectContaining({ cache: 'no-store' }),
      );
    },
  );

  it('drops the previously permitted preview and title after a fresh metadata denial', async () => {
    const recheck = deferredResponse();
    let metadataReads = 0;
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.endsWith('/text')) return json({ text: 'A permitted preview.', truncated: false });
      return metadataReads++ === 0 ? json(document) : recheck.response;
    });

    const { client } = mount();
    expect(await screen.findByRole('heading', { name: filename })).toBeVisible();
    expect(await screen.findByText('A permitted preview.')).toBeVisible();

    act(() => void client.invalidateQueries({ queryKey: ['documents', 'direct', docId] }));
    expect(await screen.findByText('Checking file access…')).toBeVisible();
    expect(screen.queryByText(filename)).not.toBeInTheDocument();
    await act(async () => recheck.finish(json({ detail: filename }, 404)));
    expect(await screen.findByText('This file isn’t available.')).toBeVisible();
    expect(screen.queryByText(filename)).not.toBeInTheDocument();
    expect(screen.queryByText('A permitted preview.')).not.toBeInTheDocument();
  });

  it.each([
    ['text/plain', '/text', 404],
    ['application/pdf', '/access-url', 409],
  ])(
    'withholds the title until preview permission is known (%s, %s, %s)',
    async (mime_type, endpoint, status) => {
      const preview = deferredResponse();
      const read = vi
        .spyOn(globalThis, 'fetch')
        .mockImplementation(async (input) =>
          String(input).endsWith(endpoint) ? preview.response : json({ ...document, mime_type }),
        );
      mount();

      await waitFor(() =>
        expect(read.mock.calls.some(([url]) => String(url).endsWith(endpoint))).toBe(true),
      );
      expect(read).toHaveBeenCalledWith(
        expect.stringMatching(new RegExp(`${endpoint}$`)),
        expect.objectContaining({ cache: 'no-store' }),
      );
      expect(screen.getByRole('heading', { name: 'Open a file' })).toBeVisible();
      expect(screen.queryByText(filename)).not.toBeInTheDocument();
      await act(async () => preview.finish(json({ title: filename, status }, status)));
      expect(await screen.findByText('This file isn’t available.')).toBeVisible();
      expect(screen.queryByText(filename)).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Download original' })).not.toBeInTheDocument();
    },
  );

  it.each(['account switch', 'unmount'] as const)(
    'drops a delayed download capability after %s',
    async (transition) => {
      const download = deferredResponse();
      let scope: AbortSignal | null | undefined;
      const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
      const read = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
        const url = String(input);
        if (url.endsWith('/access-url')) {
          expect(JSON.parse(String(init?.body))).toEqual({ purpose: 'download' });
          scope = init?.signal;
          return download.response;
        }
        if (url.endsWith('/text')) return json({ text: 'A permitted preview.', truncated: false });
        const account = new Headers(init?.headers).get('Authorization');
        return account === 'Bearer account-a' ? json(document) : json({ status: 404 }, 404);
      });

      const view = mount();
      await userEvent.click(await screen.findByRole('button', { name: 'Download original' }));
      await waitFor(() =>
        expect(read.mock.calls.some(([url]) => String(url).endsWith('/access-url'))).toBe(true),
      );
      if (transition === 'account switch') {
        act(() => setAccessToken('account-b'));
        expect(await screen.findByText('This file isn’t available.')).toBeVisible();
      } else {
        view.unmount();
      }
      await act(async () => download.finish(json(accessBody)));
      expect(click).not.toHaveBeenCalled();
      expect(scope?.aborted).toBe(true);
      expect(screen.queryByText(filename)).not.toBeInTheDocument();
    },
  );
});
