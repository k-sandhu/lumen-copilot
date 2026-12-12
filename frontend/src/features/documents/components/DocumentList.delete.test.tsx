/**
 * Document delete confirmation regression suite (#590).
 *
 * Covers the intermittent failure where the delete confirmation dialog could
 * open with inert/unreachable Delete & Cancel controls (only Escape worked):
 *   - Portal isolation so `.lc-document-list` CSS containment (`container-type`)
 *     and overflow clipping cannot trap or clip `position: fixed` controls.
 *   - Stable focus trap across background polling / query refetches.
 *   - Target ID snapshot owned by DocumentList (not DocumentRow), surviving
 *     background polling, row removal, and status/filename filter changes.
 *   - Synchronous double-click / repeat-submit deduplication (exactly one DELETE).
 *   - Accessible pending state (`Deleting…`), error retention + retry, and
 *     negative INV-1/INV-2/INV-4/INV-5 responses (404/403/401 never close as
 *     success).
 *   - Deterministic focus restoration on Cancel, Escape, and successful delete
 *     (adjacent row or filter input when the deleted row unmounts).
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderWithQuery } from '@/test/renderWithQuery';
import { DocumentList } from './DocumentList';

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function problem(status: number, title: string, detail?: string): Response {
  return new Response(JSON.stringify({ type: 'about:blank', title, status, detail }), {
    status,
    headers: { 'Content-Type': 'application/problem+json' },
  });
}

const doc = (over: Partial<Record<string, unknown>> = {}) => ({
  id: 'doc-1',
  filename: 'msa.pdf',
  mime_type: 'application/pdf',
  size_bytes: 2048,
  collection_id: 'col-1',
  owner_id: 'u-1',
  status: 'ready',
  chunk_count: 5,
  created_at: '2026-06-18T00:00:00Z',
  updated_at: '2026-06-18T00:00:00Z',
  ...over,
});

function deleteCalls(fetchSpy: { mock: { calls: unknown[][] } }) {
  return fetchSpy.mock.calls.filter(
    (call) => (call[1] as RequestInit | undefined)?.method === 'DELETE',
  );
}

afterEach(() => vi.restoreAllMocks());

describe('DocumentList delete confirmation (#590)', () => {
  it('portals the confirmation dialog outside .lc-document-list so CSS containment cannot trap controls', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse({ items: [doc()], next_cursor: null }),
    );
    const user = userEvent.setup();
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={() => {}} />);

    await screen.findByText('msa.pdf');
    await user.click(screen.getByRole('button', { name: /delete msa\.pdf/i }));

    const dialog = await screen.findByRole('alertdialog');
    const listContainer = document.querySelector('.lc-document-list');
    expect(listContainer).not.toBeNull();
    // Dialog must not live inside the `container-type: inline-size` / `overflow` table subtree.
    expect(listContainer?.contains(dialog)).toBe(false);
    expect(dialog.closest('table')).toBeNull();
    expect(dialog.parentElement).toBe(document.body);
  });

  it('keeps focus on Cancel across background refetches while a processing row is present', async () => {
    const processingDoc = doc({ id: 'doc-proc', filename: 'ingest.pdf', status: 'processing' });
    const readyDoc = doc({ id: 'doc-1', filename: 'msa.pdf', status: 'ready' });
    vi.spyOn(globalThis, 'fetch').mockImplementation(async () =>
      jsonResponse({ items: [processingDoc, readyDoc], next_cursor: null }),
    );
    const user = userEvent.setup();
    const { queryClient } = renderWithQuery(
      <DocumentList collectionId="col-1" onOpen={() => {}} />,
    );

    await screen.findByText('msa.pdf');
    await user.click(screen.getByRole('button', { name: /delete msa\.pdf/i }));
    const dialog = await screen.findByRole('alertdialog');

    const deleteBtn = within(dialog).getByRole('button', { name: /^delete$/i });
    const cancelBtn = within(dialog).getByRole('button', { name: /^cancel$/i });
    await waitFor(() => expect(deleteBtn).toHaveFocus());

    // Move focus to Cancel with Shift+Tab.
    await user.tab({ shift: true });
    expect(cancelBtn).toHaveFocus();

    // Trigger a background refetch (simulating ingestion polling).
    await act(async () => {
      await queryClient.refetchQueries({ queryKey: ['documents'] });
    });
    await new Promise((r) => setTimeout(r, 30));

    // Focus must remain on Cancel — never yanked back to the row or Delete.
    expect(cancelBtn).toHaveFocus();

    // Pressing Enter activates Cancel and closes without deleting.
    await user.keyboard('{Enter}');
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());
  });

  it('keeps the captured target stable when filters change or the row disappears during refetch', async () => {
    const alpha = doc({ id: 'doc-alpha', filename: 'alpha.pdf', status: 'processing' });
    const beta = doc({ id: 'doc-beta', filename: 'beta.pdf', status: 'failed', error: 'bad pdf' });
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (init?.method === 'DELETE') return new Response(null, { status: 204 });
      if (url.includes('status=failed')) {
        return jsonResponse({ items: [beta], next_cursor: null });
      }
      return jsonResponse({ items: [alpha, beta], next_cursor: null });
    });

    const user = userEvent.setup();
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={() => {}} />);
    await screen.findByText('alpha.pdf');

    // Open delete confirmation for alpha.pdf.
    await user.click(screen.getByRole('button', { name: /delete alpha\.pdf/i }));
    const dialog = await screen.findByRole('alertdialog');
    expect(within(dialog).getByText(/alpha\.pdf/i)).toBeInTheDocument();

    // Change filter while dialog is open so alpha.pdf drops out of the rendered table.
    fireEvent.click(screen.getByRole('button', { name: 'Failed' }));
    await waitFor(() => expect(screen.queryByText('alpha.pdf')).not.toBeInTheDocument());

    // Dialog MUST remain open and still target doc-alpha (not beta, not unmounted).
    const activeDialog = screen.getByRole('alertdialog');
    expect(within(activeDialog).getByText(/alpha\.pdf/i)).toBeInTheDocument();

    await user.click(within(activeDialog).getByRole('button', { name: /^delete$/i }));
    await waitFor(() => expect(deleteCalls(fetchSpy)).toHaveLength(1));
    expect(String(deleteCalls(fetchSpy)[0]?.[0])).toContain('/documents/doc-alpha');
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());
  });

  it('disables controls while pending, deduplicates double-clicks, and blocks Escape mid-flight', async () => {
    let resolveDelete!: (response: Response) => void;
    const pendingDelete = new Promise<Response>((resolve) => {
      resolveDelete = resolve;
    });
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation((_input, init) => {
      if (init?.method === 'DELETE') return pendingDelete;
      return Promise.resolve(jsonResponse({ items: [doc()], next_cursor: null }));
    });

    const user = userEvent.setup();
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={() => {}} />);
    await screen.findByText('msa.pdf');

    await user.click(screen.getByRole('button', { name: /delete msa\.pdf/i }));
    const dialog = await screen.findByRole('alertdialog');
    const confirmBtn = within(dialog).getByRole('button', { name: /^delete$/i });
    const cancelBtn = within(dialog).getByRole('button', { name: /^cancel$/i });

    // Rapid double-click must only dispatch ONE DELETE request.
    fireEvent.click(confirmBtn);
    fireEvent.click(confirmBtn);

    // Dialog stays open while pending with visible status and disabled controls.
    await waitFor(() => {
      expect(deleteCalls(fetchSpy)).toHaveLength(1);
      expect(screen.getByRole('alertdialog')).toBeInTheDocument();
      expect(confirmBtn).toBeDisabled();
      expect(cancelBtn).toBeDisabled();
      expect(confirmBtn).toHaveTextContent(/deleting/i);
    });

    // Escape cannot dismiss while the destructive request is in flight.
    await user.keyboard('{Escape}');
    expect(screen.getByRole('alertdialog')).toBeInTheDocument();

    // Complete deletion -> dialog closes.
    fetchSpy.mockImplementation(async () => jsonResponse({ items: [], next_cursor: null }));
    resolveDelete(new Response(null, { status: 204 }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());
  });

  it('retains the dialog on API error, announces a safe message, and allows retry to succeed', async () => {
    let attempts = 0;
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (_input, init) => {
      if (init?.method === 'DELETE') {
        attempts += 1;
        if (attempts === 1) return problem(500, 'Server Error', 'Storage timeout');
        return new Response(null, { status: 204 });
      }
      return jsonResponse({ items: attempts >= 2 ? [] : [doc()], next_cursor: null });
    });

    const user = userEvent.setup();
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={() => {}} />);
    await screen.findByText('msa.pdf');

    await user.click(screen.getByRole('button', { name: /delete msa\.pdf/i }));
    const dialog = await screen.findByRole('alertdialog');

    // First attempt fails (500): dialog stays open with error alert and enabled controls.
    await user.click(within(dialog).getByRole('button', { name: /^delete$/i }));
    const alert = await within(dialog).findByRole('alert');
    expect(alert).toHaveTextContent(/storage timeout|could not delete/i);

    const retryBtn = within(dialog).getByRole('button', { name: /^delete$/i });
    const cancelBtn = within(dialog).getByRole('button', { name: /^cancel$/i });
    expect(retryBtn).toBeEnabled();
    expect(cancelBtn).toBeEnabled();

    // Retry succeeds (204): dialog closes cleanly.
    await user.click(retryBtn);
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());
    expect(deleteCalls(fetchSpy)).toHaveLength(2);
  });

  it.each([
    [404, 'Not Found', /no longer exists|do not have access/i],
    [403, 'Forbidden', /permission/i],
    [401, 'Unauthorized', /session expired/i],
  ])(
    'does not close as success on %i failure and keeps Cancel actionable (INV-1/2/4/5)',
    async (status, title, expectedCopy) => {
      vi.spyOn(globalThis, 'fetch').mockImplementation(async (_input, init) => {
        if (init?.method === 'DELETE') return problem(status, title);
        return jsonResponse({ items: [doc()], next_cursor: null });
      });

      const user = userEvent.setup();
      renderWithQuery(<DocumentList collectionId="col-1" onOpen={() => {}} />);
      await screen.findByText('msa.pdf');

      await user.click(screen.getByRole('button', { name: /delete msa\.pdf/i }));
      const dialog = await screen.findByRole('alertdialog');
      await user.click(within(dialog).getByRole('button', { name: /^delete$/i }));

      const alert = await within(dialog).findByRole('alert');
      expect(alert).toHaveTextContent(expectedCopy);
      expect(screen.getByRole('alertdialog')).toBeInTheDocument();

      // Cancel stays actionable and closes cleanly.
      await user.click(within(dialog).getByRole('button', { name: /^cancel$/i }));
      await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());

      // Re-opening after an error starts with no stale error banner.
      await user.click(screen.getByRole('button', { name: /delete msa\.pdf/i }));
      const reopened = await screen.findByRole('alertdialog');
      expect(within(reopened).queryByRole('alert')).not.toBeInTheDocument();
      expect(within(reopened).getByRole('button', { name: /^delete$/i })).toBeEnabled();
      expect(within(reopened).getByRole('button', { name: /^cancel$/i })).toBeEnabled();
    },
  );

  it('restores focus to an adjacent surviving row after deleting a document, or the filter input when last', async () => {
    let remaining = [
      doc({ id: 'doc-1', filename: 'first.pdf' }),
      doc({ id: 'doc-2', filename: 'second.pdf' }),
    ];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      if (init?.method === 'DELETE') {
        const id = String(input).split('/').pop();
        remaining = remaining.filter((item) => item.id !== id);
        return new Response(null, { status: 204 });
      }
      return jsonResponse({ items: remaining, next_cursor: null });
    });

    const user = userEvent.setup();
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={() => {}} />);
    await screen.findByText('first.pdf');

    // Delete first.pdf -> focus moves to second.pdf's Delete button (surviving row).
    await user.click(screen.getByRole('button', { name: /delete first\.pdf/i }));
    const dialog1 = await screen.findByRole('alertdialog');
    await user.click(within(dialog1).getByRole('button', { name: /^delete$/i }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /delete second\.pdf/i })).toHaveFocus(),
    );

    // Delete the last remaining document -> focus restores to the filename filter input.
    await user.click(screen.getByRole('button', { name: /delete second\.pdf/i }));
    const dialog2 = await screen.findByRole('alertdialog');
    await user.click(within(dialog2).getByRole('button', { name: /^delete$/i }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());
    await waitFor(() =>
      expect(screen.getByLabelText(/filter documents by filename/i)).toHaveFocus(),
    );
  });

  it('closes on Escape and Space/Enter on Cancel without firing DELETE, restoring focus to opener', async () => {
    const fetchSpy = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValue(jsonResponse({ items: [doc()], next_cursor: null }));
    const user = userEvent.setup();
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={() => {}} />);

    await screen.findByText('msa.pdf');
    const opener = screen.getByRole('button', { name: /delete msa\.pdf/i });

    // Escape closes and restores focus.
    await user.click(opener);
    await screen.findByRole('alertdialog');
    await user.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());
    await waitFor(() => expect(opener).toHaveFocus());

    // Space on Cancel closes and restores focus.
    await user.click(opener);
    const dialog = await screen.findByRole('alertdialog');
    const cancelBtn = within(dialog).getByRole('button', { name: /^cancel$/i });
    cancelBtn.focus();
    await user.keyboard(' ');
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());
    await waitFor(() => expect(opener).toHaveFocus());

    expect(deleteCalls(fetchSpy)).toHaveLength(0);
  });
});
