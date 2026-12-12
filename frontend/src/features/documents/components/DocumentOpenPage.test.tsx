import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { DocumentOpenPage } from './DocumentOpenPage';

vi.mock('@/components/DocumentPreviewBody', () => ({
  DocumentPreviewBody: ({ documentId }: { documentId: string }) => <p>Preview for {documentId}</p>,
}));

const docId = '0c991ed8-635c-4f29-8658-63007ceaa3b6';

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter
        initialEntries={[`/documents/${docId}`]}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <Routes>
          <Route path="/documents/:documentId" element={<DocumentOpenPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return client;
}

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('opening a document from Home', () => {
  it.each([
    [200, { id: docId, status: 'pending', filename: 'Never show this filename' }],
    [404, { detail: 'Never show this filename' }],
  ])(
    'does not share a preview or filename on a non-ready or denied response (%s)',
    async (status, result) => {
      const read = vi.spyOn(globalThis, 'fetch').mockResolvedValue(json(result, status));
      mount();
      expect(await screen.findByText('This file isn’t available.')).toBeVisible();
      expect(screen.queryByText('Never show this filename')).not.toBeInTheDocument();
      expect(screen.queryByText(/preview for/i)).not.toBeInTheDocument();
      expect(read).toHaveBeenCalledWith(
        expect.stringMatching(new RegExp(`/documents/${docId}$`)),
        expect.objectContaining({ cache: 'no-store' }),
      );
    },
  );

  it('drops the previously permitted preview and title after a fresh denial', async () => {
    let finish: (response: Response) => void = () => {
      throw new Error('Recheck not started');
    };
    const recheck = new Promise<Response>((resolve) => {
      finish = resolve;
    });
    vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(
        json({ id: docId, status: 'ready', filename: 'Formerly permitted.pdf' }),
      )
      .mockReturnValueOnce(recheck);
    const client = mount();
    expect(await screen.findByRole('heading', { name: 'Formerly permitted.pdf' })).toBeVisible();
    expect(screen.getByText(`Preview for ${docId}`)).toBeVisible();

    act(() => void client.invalidateQueries({ queryKey: ['documents', 'direct', docId] }));
    expect(await screen.findByText('Checking file access…')).toBeVisible();
    expect(screen.queryByText('Formerly permitted.pdf')).not.toBeInTheDocument();
    await act(async () => finish(json({ detail: 'Revoked' }, 404)));
    expect(await screen.findByText('This file isn’t available.')).toBeVisible();
    expect(screen.queryByText('Formerly permitted.pdf')).not.toBeInTheDocument();
    expect(screen.queryByText(/preview for/i)).not.toBeInTheDocument();
  });
});
