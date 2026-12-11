/**
 * DeleteAssistant (#601) — the owner/admin deletion workflow over the existing
 * `DELETE /assistants/{id}` (204; non-owned / cross-tenant → 404 is the server's
 * enforcement, INV-1/INV-5):
 *   • hidden for a caller who may not manage the assistant (not owner, not admin);
 *   • offered to the owner or a tenant admin for a NEVER-PUBLISHED draft, behind an
 *     alertdialog that names the assistant and states the consequences;
 *   • for a published / disabled assistant the action is unavailable with a stated
 *     reason — deleting would drop its immutable version history (ADR-0011 §1);
 *   • Cancel / Escape fire no request; the confirm is pending-disabled and a double
 *     click deletes exactly once; an error stays in the dialog with retry;
 *   • on success it leaves the (now-404) editor for the library without re-reading
 *     the deleted assistant, and the library list is refreshed.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, screen, within, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { renderWithQuery } from '@/test/renderWithQuery';
import { setAccessToken, clearAccessToken } from '@/api';
import type { Assistant, CurrentUser } from '@/api';
import { assistantKeys } from '../model/queries';
import { DeleteAssistant } from './DeleteAssistant';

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

function makeAssistant(overrides: Partial<Assistant> = {}): Assistant {
  return {
    id: 'a1',
    name: 'Benefits helper',
    description: null,
    instructions: null,
    model: null,
    knowledgeScope: { collectionIds: [], sourceIds: [], modes: [] },
    toolAllowlist: [],
    autonomyLevel: 'suggest',
    effectiveAutonomy: 'suggest',
    owner: 'u1',
    backupOwner: null,
    status: 'draft',
    certificationState: 'none',
    featured: false,
    version: null,
    created_at: '2026-07-01T00:00:00Z',
    updated_at: '2026-07-01T00:00:00Z',
    ...overrides,
  };
}

function me(overrides: Partial<CurrentUser> = {}): CurrentUser {
  return {
    id: 'u1',
    email: 'ada@acme.com',
    tenant_id: 't1',
    tenant_name: 'Acme',
    roles: ['member'],
    created_at: '2026-07-01T00:00:00Z',
    ...overrides,
  };
}

interface Calls {
  deletes: number;
  detailGets: number;
}

/** Route the mocked fetch: GET /auth/me, DELETE /assistants/a1, the library list. */
function mockRoutes(opts: { user: CurrentUser; onDelete?: (n: number) => Response }): Calls {
  const calls: Calls = { deletes: 0, detailGets: 0 };
  vi.spyOn(globalThis, 'fetch').mockImplementation((input, init) => {
    const url = String(input);
    const method = init?.method ?? 'GET';
    if (url.includes('/auth/me')) return Promise.resolve(json(opts.user));
    if (url.match(/\/assistants\/a1$/) && method === 'DELETE') {
      calls.deletes += 1;
      return Promise.resolve(
        opts.onDelete ? opts.onDelete(calls.deletes) : new Response(null, { status: 204 }),
      );
    }
    if (url.match(/\/assistants\/a1$/) && method === 'GET') {
      calls.detailGets += 1;
      return Promise.resolve(problem(404, 'Not Found'));
    }
    return Promise.resolve(json({ items: [], next_cursor: null }));
  });
  return calls;
}

function renderDelete(assistant: Assistant) {
  return renderWithQuery(
    <MemoryRouter initialEntries={['/assistants/a1']}>
      <Routes>
        <Route path="/assistants/a1" element={<DeleteAssistant assistant={assistant} />} />
        <Route path="/assistants" element={<h1>Assistant library</h1>} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => setAccessToken('jwt'));
afterEach(() => {
  clearAccessToken();
  vi.restoreAllMocks();
});

describe('DeleteAssistant — who sees the control (INV-5)', () => {
  it('is hidden for a member who neither owns the assistant nor is an admin', async () => {
    mockRoutes({ user: me({ id: 'u9', roles: ['member'] }) });
    renderDelete(makeAssistant({ owner: 'u1' }));
    // Wait for /auth/me to resolve, then assert nothing is offered.
    await waitFor(() => expect(globalThis.fetch).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByRole('button', { name: /delete/i })).not.toBeInTheDocument();
  });

  it('is offered to a tenant admin who is not the owner', async () => {
    mockRoutes({ user: me({ id: 'u9', roles: ['admin'] }) });
    renderDelete(makeAssistant({ owner: 'u1' }));
    expect(await screen.findByRole('button', { name: /delete draft/i })).toBeEnabled();
  });

  it('is offered to the owner', async () => {
    mockRoutes({ user: me() });
    renderDelete(makeAssistant());
    expect(await screen.findByRole('button', { name: /delete draft/i })).toBeEnabled();
  });
});

describe('DeleteAssistant — published assistants keep their history (ADR-0011 §1)', () => {
  it('disables deletion of a published assistant with a stated reason, firing nothing', async () => {
    const calls = mockRoutes({ user: me() });
    const user = userEvent.setup();
    renderDelete(makeAssistant({ status: 'published', version: 2 }));
    const button = await screen.findByRole('button', { name: /delete/i });
    expect(button).toBeDisabled();
    expect(button).toHaveAccessibleDescription(/immutable version history/i);
    await user.click(button);
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(calls.deletes).toBe(0);
  });

  it('also keeps a disabled (previously published) assistant', async () => {
    mockRoutes({ user: me() });
    renderDelete(makeAssistant({ status: 'disabled', version: 1 }));
    expect(await screen.findByRole('button', { name: /delete/i })).toBeDisabled();
  });
});

describe('DeleteAssistant — confirm workflow', () => {
  it('names the assistant and its consequences; Cancel and Escape delete nothing', async () => {
    const calls = mockRoutes({ user: me() });
    const user = userEvent.setup();
    renderDelete(makeAssistant());

    await user.click(await screen.findByRole('button', { name: /delete draft/i }));
    const dialog = await screen.findByRole('alertdialog', { name: /delete “benefits helper”/i });
    expect(dialog).toHaveAccessibleDescription(/permanently/i);
    expect(dialog).toHaveAccessibleDescription(/can’t be undone/i);
    expect(dialog).toHaveAccessibleDescription(/never been published/i);

    await user.click(within(dialog).getByRole('button', { name: /cancel/i }));
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /delete draft/i }));
    await screen.findByRole('alertdialog');
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(calls.deletes).toBe(0);
  });

  it('deletes exactly once on a double click, then leaves for the library', async () => {
    // The DELETE is held open so the pending state is observable and a second
    // click lands while it is in flight.
    let release: (r: Response) => void = () => {};
    const calls: Calls = { deletes: 0, detailGets: 0 };
    vi.spyOn(globalThis, 'fetch').mockImplementation((input, init) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (url.includes('/auth/me')) return Promise.resolve(json(me()));
      if (url.match(/\/assistants\/a1$/) && method === 'DELETE') {
        calls.deletes += 1;
        return new Promise<Response>((r) => {
          release = r;
        });
      }
      if (url.match(/\/assistants\/a1$/) && method === 'GET') {
        calls.detailGets += 1;
        return Promise.resolve(problem(404, 'Not Found'));
      }
      return Promise.resolve(json({ items: [], next_cursor: null }));
    });
    const user = userEvent.setup();
    const { queryClient } = renderDelete(makeAssistant());
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries');

    await user.click(await screen.findByRole('button', { name: /delete draft/i }));
    const dialog = await screen.findByRole('alertdialog');
    const confirm = within(dialog).getByRole('button', { name: /^delete draft$/i });
    // Two back-to-back synchronous clicks on the confirm.
    fireEvent.click(confirm);
    fireEvent.click(confirm);

    // Pending: the confirm is disabled with a busy label; Cancel can't abandon it.
    expect(await within(dialog).findByRole('button', { name: /deleting/i })).toBeDisabled();
    expect(within(dialog).getByRole('button', { name: /cancel/i })).toBeDisabled();
    expect(calls.deletes).toBe(1);

    release(new Response(null, { status: 204 }));
    expect(await screen.findByRole('heading', { name: /assistant library/i })).toBeInTheDocument();
    expect(calls.deletes).toBe(1);
    // The deleted head is never re-read (no flash of a 404 editor) …
    expect(calls.detailGets).toBe(0);
    // … and the library list (and any assistant picker under it) is refreshed.
    expect(invalidate).toHaveBeenCalledWith({ queryKey: assistantKeys.list() });
  });

  it('keeps an error inside the dialog and lets the user retry', async () => {
    const calls = mockRoutes({
      user: me(),
      onDelete: (n) =>
        n === 1 ? problem(500, 'Server Error') : new Response(null, { status: 204 }),
    });
    const user = userEvent.setup();
    renderDelete(makeAssistant());

    await user.click(await screen.findByRole('button', { name: /delete draft/i }));
    const dialog = await screen.findByRole('alertdialog');
    await user.click(within(dialog).getByRole('button', { name: /^delete draft$/i }));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent(/couldn’t delete/i);

    // Retry from the same dialog.
    await user.click(within(dialog).getByRole('button', { name: /^delete draft$/i }));
    expect(await screen.findByRole('heading', { name: /assistant library/i })).toBeInTheDocument();
    expect(calls.deletes).toBe(2);
  });

  it('explains a 404 (already deleted / no access) without claiming success', async () => {
    mockRoutes({ user: me(), onDelete: () => problem(404, 'Not Found') });
    const user = userEvent.setup();
    renderDelete(makeAssistant());

    await user.click(await screen.findByRole('button', { name: /delete draft/i }));
    const dialog = await screen.findByRole('alertdialog');
    await user.click(within(dialog).getByRole('button', { name: /^delete draft$/i }));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent(
      /no longer exists, or you don’t have access/i,
    );
    expect(screen.queryByRole('heading', { name: /assistant library/i })).not.toBeInTheDocument();
  });
});
