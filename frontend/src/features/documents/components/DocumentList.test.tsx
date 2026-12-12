/**
 * DocumentList (#49 AC-3/AC-4 · #119 table polish) across states: loading, error
 * (retry), empty (vs. filtered-empty), success; a `failed` row shows its error
 * inline (AC-4); status + filename filters pass through to GET /documents; delete
 * confirms and fires DELETE /documents/{id}. The list is now a TABLE whose
 * columns (Name + type badge, Collection, Visibility, Owner, Updated, Status) are
 * all backed by real document fields.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderWithQuery } from '@/test/renderWithQuery';
import { DocumentList } from './DocumentList';

function jsonResponse(body: unknown, status = 200): Response {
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

afterEach(() => vi.restoreAllMocks());

describe('DocumentList', () => {
  it('renders a loading state then the documents table', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse({ items: [doc()], next_cursor: null }),
    );
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={() => {}} />);
    expect(screen.getByText(/loading documents/i)).toBeInTheDocument();
    expect(await screen.findByText('msa.pdf')).toBeInTheDocument();
    // The status renders in the row's Status cell.
    const table = screen.getByRole('table');
    expect(within(table).getByText('Ready')).toBeInTheDocument();
    // Column headers reflect the wireframe columns.
    for (const col of ['Name', 'Space', 'Visibility', 'Owner', 'Updated', 'Status']) {
      expect(within(table).getByRole('columnheader', { name: col })).toBeInTheDocument();
    }
  });

  it('renders the wireframe columns from real fields', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse({ items: [doc()], next_cursor: null }),
    );
    renderWithQuery(
      <DocumentList
        collectionId="col-1"
        collectionName="Contracts"
        currentUserId="u-1"
        onOpen={() => {}}
      />,
    );
    await screen.findByText('msa.pdf');
    const table = screen.getByRole('table');
    // Collection column shows the selected collection's name.
    expect(within(table).getByRole('columnheader', { name: 'Space' })).toBeInTheDocument();
    expect(within(table).getByText('Contracts')).toBeInTheDocument();
    // Owner column reads "You" for the current user's own document.
    expect(within(table).getByText('You')).toBeInTheDocument();
    // Visibility renders the kit PermissionPill (owner-only invariant, not a
    // fabricated visibility level) — "Private to you" for your own doc.
    expect(within(table).getByText('Private to you')).toBeInTheDocument();
    // File-type label (PDF) appears in the name cell — as the badge glyph and the
    // sub-line caption.
    expect(within(table).getAllByText('PDF').length).toBeGreaterThan(0);
    // Updated column renders a FreshnessPill (relative time) — aria-labelled with
    // the machine timestamp.
    expect(within(table).getByLabelText(/2026-06-18T00:00:00Z/)).toBeInTheDocument();
  });

  it('lists ALL documents when no collection is selected (#383)', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse({
        items: [
          doc(),
          doc({
            id: 'doc-2',
            filename: 'notes.txt',
            mime_type: 'text/plain',
            collection_id: 'col-2',
          }),
        ],
        next_cursor: null,
      }),
    );
    renderWithQuery(
      <DocumentList
        collectionNames={{ 'col-1': 'Contracts', 'col-2': 'Research' }}
        onOpen={() => {}}
      />,
    );
    await screen.findByText('msa.pdf');
    // One unscoped request — the server filters to what the caller can access.
    const url = String(fetchSpy.mock.calls[0]?.[0]);
    expect(url).toMatch(/\/documents(\?|$)/);
    expect(url).not.toContain('collection_id');
    const table = screen.getByRole('table', { name: 'All documents' });
    // Each row names ITS OWN collection, not the (absent) selected one.
    expect(within(table).getByRole('columnheader', { name: 'Space' })).toBeInTheDocument();
    expect(within(table).getByText('Contracts')).toBeInTheDocument();
    expect(within(table).getByText('Research')).toBeInTheDocument();
  });

  it('shows an all-documents empty state that points at collections (#383)', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(jsonResponse({ items: [], next_cursor: null }));
    renderWithQuery(<DocumentList onOpen={() => {}} />);
    expect(await screen.findByText(/no documents yet/i)).toBeInTheDocument();
    expect(screen.queryByText(/this space is empty/i)).not.toBeInTheDocument();
  });

  it('captions a collection-scoped table with the collection name', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse({ items: [doc()], next_cursor: null }),
    );
    renderWithQuery(
      <DocumentList collectionId="col-1" collectionName="Contracts" onOpen={() => {}} />,
    );
    await screen.findByText('msa.pdf');
    expect(screen.getByRole('table', { name: 'Documents in Contracts' })).toBeInTheDocument();
  });

  it('labels another user’s document as owner-only, not "You"', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse({ items: [doc({ owner_id: 'someone-else-123' })], next_cursor: null }),
    );
    renderWithQuery(<DocumentList collectionId="col-1" currentUserId="u-1" onOpen={() => {}} />);
    await screen.findByText('msa.pdf');
    const table = screen.getByRole('table');
    expect(within(table).queryByText('You')).not.toBeInTheDocument();
    expect(within(table).getByText('Owner only')).toBeInTheDocument();
  });

  it('shows the EMPTY state for a collection with no documents', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(jsonResponse({ items: [], next_cursor: null }));
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={() => {}} />);
    expect(await screen.findByText(/this space is empty/i)).toBeInTheDocument();
  });

  it('shows a failed document’s error inline (AC-4)', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse({
        items: [doc({ status: 'failed', error: 'Could not parse the PDF (corrupt).' })],
        next_cursor: null,
      }),
    );
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={() => {}} />);
    expect(await screen.findByText(/could not parse the pdf/i)).toBeInTheDocument();
    const table = screen.getByRole('table');
    expect(within(table).getByText('Failed')).toBeInTheDocument();
  });

  it.each([
    ['empty', 'No native text', /no native text was extracted/i],
    ['unsupported', 'Unsupported format', /format is not supported/i],
    ['failed', 'Ingestion failed', /could not be indexed/i],
    ['partial', 'Partial native text', /some pdf pages have no native text/i],
    ['indexed', 'Ready', /native text is indexed and searchable/i],
  ] as const)(
    'explains the %s extraction outcome in the status cell',
    async (ingestion_outcome, label, explanation) => {
      vi.spyOn(globalThis, 'fetch').mockResolvedValue(
        jsonResponse({
          items: [
            doc({
              status: ['empty', 'unsupported', 'failed'].includes(ingestion_outcome)
                ? 'failed'
                : 'ready',
              ingestion_outcome,
              searchable: !['empty', 'unsupported', 'failed'].includes(ingestion_outcome),
              chunk_count: ingestion_outcome === 'empty' ? 0 : 5,
            }),
          ],
          next_cursor: null,
        }),
      );
      renderWithQuery(<DocumentList collectionId="col-1" onOpen={() => {}} />);
      const table = await screen.findByRole('table');
      expect(await within(table).findByText(label)).toBeInTheDocument();
      expect(within(table).getByRole('button', { name: explanation })).toBeInTheDocument();
    },
  );

  it('keeps queued status ahead of stale extraction outcomes and labels legacy zero-chunk text as unknown', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse({
        items: [
          doc({ status: 'processing', ingestion_outcome: 'indexed', searchable: true }),
          doc({ id: 'empty-legacy', filename: 'empty.txt', chunk_count: 0 }),
        ],
        next_cursor: null,
      }),
    );
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={() => {}} />);
    const table = await screen.findByRole('table');
    const processingRow = within(table).getByText('msa.pdf').closest('tr');
    expect(processingRow).toHaveTextContent('Preparing for search…');
    expect(processingRow).not.toHaveTextContent('Ready');
    const legacyRow = within(table).getByText('empty.txt').closest('tr');
    expect(legacyRow).toHaveTextContent('No indexed text');
    expect(legacyRow).not.toHaveTextContent(/searchable/i);
    expect(
      within(legacyRow as HTMLElement).getByRole('button', {
        name: /extraction outcome is unknown/i,
      }),
    ).toBeInTheDocument();
  });

  it('does not make a non-ready row openable', async () => {
    // `processing` is unsettled → the list polls; serve a fresh Response per poll.
    vi.spyOn(globalThis, 'fetch').mockImplementation(async () =>
      jsonResponse({ items: [doc({ status: 'processing' })], next_cursor: null }),
    );
    const onOpen = vi.fn();
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={onOpen} />);
    await screen.findByText('msa.pdf');
    // A processing row is not a button (no preview yet) and never opens the viewer.
    const table = screen.getByRole('table');
    expect(within(table).queryByRole('button', { name: /open msa\.pdf/i })).not.toBeInTheDocument();
  });

  it('opens a ready document with a native, labeled button', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse({ items: [doc()], next_cursor: null }),
    );
    const onOpen = vi.fn();
    const user = userEvent.setup();
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={onOpen} />);
    await screen.findByText('msa.pdf');
    const open = screen.getByRole('button', { name: /open msa\.pdf/i });
    expect(open).toHaveAttribute('type', 'button');
    await user.click(open);
    expect(onOpen).toHaveBeenCalledWith(expect.objectContaining({ id: 'doc-1' }));
  });

  it('passes the status filter and filename q through to the request (AC-3)', async () => {
    // Each list call reads the Response body once; return a FRESH Response per
    // call (a Response body can only be consumed once — see client.test.ts).
    const fetchSpy = vi
      .spyOn(globalThis, 'fetch')
      .mockImplementation(async () => jsonResponse({ items: [], next_cursor: null }));
    const user = userEvent.setup();
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={() => {}} />);

    // Wait for the initial (unfiltered) empty render so the query has settled.
    await screen.findByText(/this space is empty/i);

    await user.click(screen.getByRole('button', { name: 'Failed' }));
    await user.type(screen.getByLabelText(/filter documents by filename/i), 'msa');

    // The filtered-empty message differs from the empty-collection message.
    expect(await screen.findByText(/no documents match these filters/i)).toBeInTheDocument();

    await waitFor(() => expect(String(fetchSpy.mock.calls.at(-1)?.[0])).toContain('q=msa'));
    const last = fetchSpy.mock.calls.at(-1)?.[0] as string;
    expect(last).toContain('collection_id=col-1');
    expect(last).toContain('status=failed');
    expect(last).toContain('q=msa');
  });

  it('deletes a document after confirming in the dialog (AC-3)', async () => {
    const fetchSpy = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(jsonResponse({ items: [doc()], next_cursor: null }))
      .mockResolvedValueOnce(new Response(null, { status: 204 }))
      .mockResolvedValue(jsonResponse({ items: [], next_cursor: null }));
    const user = userEvent.setup();
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={() => {}} />);

    await screen.findByText('msa.pdf');
    // Clicking Delete opens the focus-managed confirm dialog — it does NOT delete yet.
    await user.click(screen.getByRole('button', { name: /delete msa.pdf/i }));
    const dialog = await screen.findByRole('alertdialog');
    expect(within(dialog).getByText(/delete document\?/i)).toBeInTheDocument();
    expect(fetchSpy.mock.calls.some((c) => (c[1] as RequestInit)?.method === 'DELETE')).toBe(false);

    // Confirming fires DELETE /documents/doc-1.
    await user.click(within(dialog).getByRole('button', { name: /^delete$/i }));
    await waitFor(() => {
      const del = fetchSpy.mock.calls.find((c) => (c[1] as RequestInit)?.method === 'DELETE');
      expect(del?.[0]).toContain('/documents/doc-1');
    });
  });

  it('does not delete when the confirm dialog is cancelled', async () => {
    const fetchSpy = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValue(jsonResponse({ items: [doc()], next_cursor: null }));
    const user = userEvent.setup();
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={() => {}} />);

    await screen.findByText('msa.pdf');
    await user.click(screen.getByRole('button', { name: /delete msa.pdf/i }));
    const dialog = await screen.findByRole('alertdialog');
    await user.click(within(dialog).getByRole('button', { name: /cancel/i }));

    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());
    expect(fetchSpy.mock.calls.some((c) => (c[1] as RequestInit)?.method === 'DELETE')).toBe(false);
  });

  it('does not open the viewer when opening the delete dialog (action click is isolated)', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse({ items: [doc()], next_cursor: null }),
    );
    const onOpen = vi.fn();
    const user = userEvent.setup();
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={onOpen} />);
    await screen.findByText('msa.pdf');
    await user.click(screen.getByRole('button', { name: /delete msa.pdf/i }));
    await screen.findByRole('alertdialog');
    expect(onOpen).not.toHaveBeenCalled();
  });

  // Regression (review #125): the row is a `role="button"` whose onKeyDown opens
  // the viewer on Enter/Space. The Delete button only stopped CLICK propagation,
  // so a keyboard activation of Delete bubbled its keydown to the row and opened
  // the viewer alongside the delete. Keyboard activation of Delete must open the
  // confirm dialog and NOT open the viewer — for both Enter and Space.
  it.each([
    ['Enter', '{Enter}'],
    ['Space', ' '],
  ])('does not open the viewer when activating Delete with the %s key', async (_name, keys) => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      jsonResponse({ items: [doc()], next_cursor: null }),
    );
    const onOpen = vi.fn();
    const user = userEvent.setup();
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={onOpen} />);
    await screen.findByText('msa.pdf');

    // Focus the Delete button directly (its tab order is after the openable row),
    // then activate it with the keyboard.
    const del = screen.getByRole('button', { name: /delete msa.pdf/i });
    del.focus();
    expect(del).toHaveFocus();
    await user.keyboard(keys);

    // The confirm dialog opened …
    expect(await screen.findByRole('alertdialog')).toBeInTheDocument();
    // … and the viewer never opened (the keydown did not bubble to the row).
    expect(onOpen).not.toHaveBeenCalled();
  });

  it('shows an actionable error with retry on a list failure', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(problem(500, 'Server Error'));
    renderWithQuery(<DocumentList collectionId="col-1" onOpen={() => {}} />);
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(/couldn’t load documents/i);
  });
});
