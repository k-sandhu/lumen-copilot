import { afterEach, expect, it, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { renderWithQuery } from '@/test/renderWithQuery';
import { DocumentsPanel } from './DocumentsPanel';

vi.mock('@/features/auth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/features/auth')>()),
  useCurrentUser: () => ({ data: { id: 'u1' } }),
}));
vi.mock('./DocumentList', () => ({
  DocumentList: ({
    collectionId,
    collectionNames,
  }: {
    collectionId?: string;
    collectionNames?: Readonly<Record<string, string>>;
  }) => (
    <div>
      Document list: {collectionId ?? 'all'}
      {collectionNames && ` names: ${Object.values(collectionNames).join(',')}`}
    </div>
  ),
}));
vi.mock('./DocumentUpload', () => ({
  DocumentUpload: ({ collectionId }: { collectionId?: string }) => (
    <div>Upload target: {collectionId ?? 'none'}</div>
  ),
}));

function json(items: unknown[]) {
  return new Response(JSON.stringify({ items, next_cursor: null }), {
    headers: { 'Content-Type': 'application/json' },
  });
}
function mockCollections() {
  vi.spyOn(globalThis, 'fetch').mockImplementation(async () =>
    json([
      { id: 'c1', name: 'Policies', document_count: 1 },
      { id: 'c2', name: 'Other', document_count: 2 },
    ]),
  );
}
afterEach(() => vi.restoreAllMocks());

it('lands on the All documents scope, not an arbitrary first collection (#383)', async () => {
  mockCollections();
  renderWithQuery(<DocumentsPanel />);
  // Every document the caller can see, with collection names for the column.
  expect(await screen.findByText(/Document list: all names: Policies,Other/)).toBeInTheDocument();
  expect(screen.getByRole('heading', { level: 2, name: 'All documents' })).toBeInTheDocument();
  // Uploads still need an explicit target collection.
  expect(screen.getByText('Upload target: none')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: /Choose space/ })).toHaveTextContent('All documents');
  const allRow = screen.getByRole('button', { name: 'All documents' });
  expect(allRow).toHaveAttribute('aria-current', 'true');

  // Collection scoping stays a filter, and the heading follows the scope.
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: /^Other/ }));
  expect(screen.getByText('Document list: c2', { exact: false })).toBeInTheDocument();
  expect(screen.getByRole('heading', { level: 2, name: 'Other' })).toBeInTheDocument();
  expect(screen.getByText('Upload target: c2')).toBeInTheDocument();

  // …and the All documents entry widens it back.
  await user.click(screen.getByRole('button', { name: 'All documents' }));
  expect(screen.getByText(/Document list: all/)).toBeInTheDocument();
  expect(screen.getByRole('heading', { level: 2, name: 'All documents' })).toBeInTheDocument();
});

it('offers a labelled disclosure and preserves selection/upload target with focus return', async () => {
  mockCollections();
  renderWithQuery(<DocumentsPanel />);
  await screen.findByText(/Document list: all/);
  const user = userEvent.setup();
  const trigger = screen.getByRole('button', { name: /Choose space/ });
  expect(trigger).toHaveAttribute('aria-expanded', 'false');
  expect(trigger).toHaveTextContent('All documents');
  const panel = document.getElementById(trigger.getAttribute('aria-controls')!);
  expect(panel).toHaveAttribute('data-open', 'false');
  expect(panel).toHaveAccessibleName('Document spaces');
  expect(
    screen.queryByRole('button', { name: /new folder|create folder/i }),
  ).not.toBeInTheDocument();
  expect(screen.queryByText(/knowledge base/i)).not.toBeInTheDocument();
  await user.click(trigger);
  expect(trigger).toHaveAttribute('aria-expanded', 'true');
  expect(panel).toHaveAttribute('data-open', 'true');
  await user.click(screen.getByRole('button', { name: /^Other/ }));
  expect(trigger).toHaveFocus();
  expect(trigger).toHaveAttribute('aria-expanded', 'false');
  expect(trigger).toHaveTextContent('Other');
  expect(screen.getByText('Document list: c2', { exact: false })).toBeInTheDocument();
  expect(screen.getByText('Upload target: c2')).toBeInTheDocument();
  await user.click(trigger);
  await user.keyboard('{Escape}');
  expect(trigger).toHaveAttribute('aria-expanded', 'false');
  expect(trigger).toHaveFocus();
});

it('keeps empty and failed collection navigation reachable through the disclosure', async () => {
  vi.spyOn(globalThis, 'fetch')
    .mockResolvedValueOnce(
      new Response(JSON.stringify({ title: 'Unavailable', status: 503 }), {
        status: 503,
        headers: { 'Content-Type': 'application/problem+json' },
      }),
    )
    .mockImplementation(async () => json([]));
  renderWithQuery(<DocumentsPanel />);
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: /Choose space/ }));
  const retry = await screen.findByRole('button', { name: 'Retry' });
  await user.click(retry);
  await waitFor(() =>
    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument(),
  );
  expect(screen.getByText(/no spaces yet/i)).toBeInTheDocument();
  expect(screen.getByText(/create a space in Spaces/i)).toBeInTheDocument();
  expect(screen.getByText('Upload target: none')).toBeInTheDocument();
});
