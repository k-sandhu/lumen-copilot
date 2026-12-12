import { act, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { clearAccessToken, setAccessToken } from '@/api';
import type { Assistant, CurrentUser, Member, MemberList } from '@/api';
import { currentUserQueryKey } from '@/features/auth';
import { renderWithQuery } from '@/test/renderWithQuery';
import { AssistantEditor } from './AssistantEditor';
import { AssistantLibrary } from './AssistantLibrary';

const protectedEmail = 'roster-only@example.test';
const changed = '2026-12-01T00:00:00Z';
const assistant: Assistant = {
  id: 'a1',
  name: 'Benefits fixture',
  description: null,
  instructions: null,
  model: null,
  knowledgeScope: { collectionIds: [], sourceIds: [], modes: [] },
  toolAllowlist: ['search_text'],
  autonomyLevel: 'suggest',
  effectiveAutonomy: 'suggest',
  owner: 'roster-person',
  backupOwner: null,
  status: 'draft',
  certificationState: 'none',
  featured: false,
  version: null,
  created_at: changed,
  updated_at: changed,
};
const roster: Member[] = [
  { id: assistant.owner, email: protectedEmail, role: ['member'], email_attested_at: null },
];

function user(role: 'member' | 'security' | 'admin'): CurrentUser {
  return {
    id: role === 'admin' ? 'admin-fixture' : 'viewer-fixture',
    tenant_id: role === 'admin' ? 'admin-tenant' : 'viewer-tenant',
    tenant_name: 'Fixture tenant',
    email: `${role}@example.test`,
    roles: [role],
    created_at: changed,
  };
}

const page = <Item,>(items: Item[]) => ({ items, next_cursor: null });
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

function mockRequests(role: 'member' | 'security' | 'admin', pending?: Promise<Response>) {
  const rosterRequests: (AbortSignal | null | undefined)[] = [];
  const roleRequests: string[] = [];
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const path = new URL(String(input), 'http://fixture.test').pathname;
    const viewer =
      new Headers(init?.headers).get('Authorization') === 'Bearer switched-member'
        ? 'member'
        : role;
    if (path.endsWith('/auth/me')) {
      roleRequests.push(viewer);
      return json(user(viewer));
    }
    if (path.endsWith('/admin/members')) {
      rosterRequests.push(init?.signal);
      return viewer === 'admin' ? (pending ?? json(page(roster))) : json({ status: 403 }, 403);
    }
    if (path.endsWith('/assistants/a1')) return json(assistant);
    if (path.endsWith('/assistants')) return json(page([assistant]));
    return json(page([]));
  });
  return { rosterRequests, roleRequests };
}

function mount(view: 'editor' | 'library') {
  return renderWithQuery(
    <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
      {view === 'editor' ? <AssistantEditor assistantId="a1" /> : <AssistantLibrary />}
    </MemoryRouter>,
  );
}

beforeEach(() => setAccessToken('initial-viewer'));
afterEach(() => {
  clearAccessToken();
  vi.restoreAllMocks();
});

describe('Assistant admin-roster authorization', () => {
  it.each([
    ['library', 'member'],
    ['library', 'security'],
    ['editor', 'member'],
    ['editor', 'security'],
  ] as const)('keeps the %s available and never queries the roster for %s', async (view, role) => {
    const calls = mockRequests(role);
    const { queryClient } = mount(view);
    act(() => queryClient.setQueryData<MemberList>(['admin', 'members'], page(roster)));

    if (view === 'editor') {
      expect(await screen.findByText(/member roster is admin-only/i)).toBeVisible();
      expect(screen.queryByLabelText('Loading members')).not.toBeInTheDocument();
      expect(screen.queryByRole('combobox', { name: 'Owner' })).not.toBeInTheDocument();
    } else {
      expect(await screen.findByRole('article', { name: 'Assistant Benefits fixture' })).toBeVisible();
    }
    expect(calls.rosterRequests).toEqual([]);
    expect(screen.queryByText(protectedEmail)).not.toBeInTheDocument();
    await waitFor(() => expect(calls.roleRequests).toEqual([role]));
  });

  it('displays an admin roster then hides it on a same-account role change', async () => {
    const calls = mockRequests('admin');
    const { queryClient } = mount('editor');
    expect(await screen.findByRole('option', { name: protectedEmail })).toBeVisible();
    expect(calls.rosterRequests).toHaveLength(1);

    act(() => {
      queryClient.setQueryData(currentUserQueryKey, { ...user('admin'), roles: ['security'] });
    });
    expect(await screen.findByText(/member roster is admin-only/i)).toBeVisible();
    expect(screen.queryByRole('option', { name: protectedEmail })).not.toBeInTheDocument();
    expect(calls.rosterRequests).toHaveLength(1);
  });

  it('cancels a late admin roster when the account changes in place', async () => {
    let resolve!: (response: Response) => void;
    const pending = new Promise<Response>((finish) => {
      resolve = finish;
    });
    const calls = mockRequests('admin', pending);
    mount('library');
    expect(await screen.findByRole('article', { name: 'Assistant Benefits fixture' })).toBeVisible();
    await waitFor(() => expect(calls.rosterRequests).toHaveLength(1));

    act(() => setAccessToken('switched-member', 'login'));
    await waitFor(() => expect(calls.roleRequests).toEqual(['admin', 'member']));
    await act(async () => resolve(json(page(roster))));
    expect(calls.rosterRequests[0]?.aborted).toBe(true);
    expect(calls.rosterRequests).toHaveLength(1);
    expect(screen.queryByText(protectedEmail)).not.toBeInTheDocument();
  });
});
