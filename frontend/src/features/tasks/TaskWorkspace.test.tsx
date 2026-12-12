import { focusManager, QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { clearAccessToken, setAccessToken } from '@/api';
import { PrincipalLifecycle } from '@/features/auth';
import { TaskWorkspace } from './TaskWorkspace';

const listId = '1e30526f-d022-435b-8338-9f29fdc50d32';
const taskId = 'ad3c48ae-3259-423a-ab84-628c427a8ff6';
const self = '9fd1302a-6955-459d-a9f6-8d0143bf4630';
const another = '62666fba-0d20-41eb-897a-b05e8680d6f5';
const stamp = '2026-12-11T10:00:00Z';
const list = {
  id: listId,
  name: 'Launch checklist',
  owner_id: self,
  kind: 'team',
  version: 1,
  created_at: stamp,
};
const members = [
  { id: self, email: 'owner@example.test' },
  { id: another, email: 'member@example.test' },
];
const details = { ...list, members };
const original = {
  id: taskId,
  list_id: listId,
  title: 'Review draft',
  notes: 'Original note',
  assignee_id: self,
  due_date: null,
  version: 1,
  completed_at: null,
  created_at: stamp,
  updated_at: stamp,
};
const indexPath = '/tasks';
const listPath = `${indexPath}/${listId}`;
const taskPath = `${listPath}/${taskId}`;
const listApi = `/task-lists/${listId}`;
const taskApi = `${listApi}/tasks/${taskId}`;
const page = { items: [], next_cursor: null };

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

type Override = (path: string, init?: RequestInit) => Response | Promise<Response> | undefined;

function fixture(override?: Override, viewer = self) {
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const path = new URL(String(input), 'https://fixture.test').pathname.replace(/^\/api\/v1/, '');
    const custom = override?.(path, init);
    if (custom) return custom;
    if (path === '/auth/me')
      return json({ id: viewer, email: 'signed-in@example.test', roles: [] });
    if (path === '/task-lists') return json({ items: [list], next_cursor: null });
    if (path === listApi) return json(details);
    if (path === taskApi) return json(original);
    if (path === `${listApi}/tasks`) return json(page);
    throw new Error(`Unexpected request: ${path}`);
  });
}

function mount(path: string) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const user = userEvent.setup();
  render(
    <QueryClientProvider client={queryClient}>
      <PrincipalLifecycle>
        <MemoryRouter
          initialEntries={[path]}
          future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
        >
          <Routes>
            <Route path="/tasks" element={<TaskWorkspace />} />
            <Route path="/tasks/:listId" element={<TaskWorkspace />} />
            <Route path="/tasks/:listId/:taskId" element={<TaskWorkspace />} />
          </Routes>
        </MemoryRouter>
      </PrincipalLifecycle>
    </QueryClientProvider>,
  );
  return user;
}

beforeEach(() => setAccessToken('signed-in-account'));
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  clearAccessToken();
});

describe('Tasks workspace', () => {
  it('shows list summaries and creates a personal list with an explicit kind', async () => {
    const create = vi.fn();
    fixture((path, init) => {
      if (path !== '/task-lists' || init?.method !== 'POST') return;
      create(JSON.parse(String(init.body)));
      return json({ ...list, kind: 'personal' }, 201);
    });
    const user = mount(indexPath);
    expect(await screen.findByRole('link', { name: /Launch checklist/ })).toHaveAttribute(
      'href',
      listPath,
    );
    expect(screen.queryByText('member@example.test')).toBeNull();
    await user.click(screen.getByRole('button', { name: 'New list' }));
    await user.type(screen.getByLabelText('List name'), '  My priorities  ');
    await user.click(screen.getByRole('button', { name: 'Create list' }));
    await waitFor(() =>
      expect(create).toHaveBeenCalledWith({ name: 'My priorities', kind: 'personal' }),
    );
  });

  it('loads exact task detail outside the page and rereads it without caching', async () => {
    const fetch = fixture();
    mount(taskPath);
    expect(await screen.findByRole('heading', { name: 'Review draft' })).toBeVisible();
    expect(await screen.findByLabelText('Notes')).toHaveValue('Original note');
    const reads = fetch.mock.calls.filter(([url]) => String(url).endsWith(taskApi));
    expect(reads).toHaveLength(1);
    expect(reads[0]?.[1]?.cache).toBe('no-store');
  });

  it('supports keyboard resizing and restores the same task editor with its unsaved draft', async () => {
    fixture();
    const user = mount(taskPath);
    const notes = await screen.findByRole('textbox', { name: 'Notes' });
    await user.type(notes, ' draft stays here');

    const width = screen.getByRole('separator', { name: 'Resize Task details width' });
    const height = screen.getByRole('separator', { name: 'Resize Task details height' });
    const originalWidth = Number(width.getAttribute('aria-valuenow'));
    const originalHeight = Number(height.getAttribute('aria-valuenow'));
    width.focus();
    await user.keyboard('{ArrowLeft}');
    expect(Number(width.getAttribute('aria-valuenow'))).toBeGreaterThan(originalWidth);
    expect(Number(height.getAttribute('aria-valuenow'))).toBe(originalHeight);
    height.focus();
    await user.keyboard('{ArrowDown}');
    expect(Number(height.getAttribute('aria-valuenow'))).toBeGreaterThan(originalHeight);

    await user.click(screen.getByRole('button', { name: 'Hide Task details' }));
    expect(screen.queryByRole('textbox', { name: 'Notes' })).toBeNull();
    const restore = screen.getByRole('button', { name: 'Show Task details' });
    expect(restore).toHaveFocus();
    await user.click(restore);
    expect(screen.getByRole('textbox', { name: 'Notes' })).toBe(notes);
    expect(notes).toHaveValue('Original note draft stays here');
    await user.click(screen.getByRole('button', { name: 'Reset Task details layout' }));
    expect(
      Number(
        screen
          .getByRole('separator', { name: 'Resize Task details width' })
          .getAttribute('aria-valuenow'),
      ),
    ).toBe(originalWidth);
  });

  it('uses a generic denial without displaying the task or roster', async () => {
    fixture((path) =>
      path === taskApi ? json({ status: 404, title: 'Private task name' }, 404) : undefined,
    );
    mount(taskPath);
    expect(await screen.findByText('This task is unavailable.')).toBeVisible();
    expect(screen.queryByText('Private task name')).toBeNull();
    expect(screen.queryByText('Review draft')).toBeNull();
    expect(screen.queryByText('member@example.test')).toBeNull();
  });

  it('requires confirmation of list-wide access and sends the exact scoped address', async () => {
    const invite = vi.fn();
    fixture((path, init) => {
      if (path !== `${listApi}/members` || init?.method !== 'POST') return;
      invite(JSON.parse(String(init.body)));
      return json({ ...details, version: 2 });
    });
    const user = mount(listPath);
    await user.click(await screen.findByRole('button', { name: 'Members' }));
    expect(screen.getByText('member@example.test')).toBeVisible();
    await user.type(screen.getByLabelText('Account email'), 'reviewer@example.test');
    await user.click(screen.getByRole('button', { name: 'Review access' }));
    expect(screen.getByText(/all existing and future tasks/i)).toBeVisible();
    expect(screen.getByText('reviewer@example.test')).toBeVisible();
    expect(invite).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'Grant access' }));
    await waitFor(() =>
      expect(invite).toHaveBeenCalledWith({
        email: 'reviewer@example.test',
        version: 1,
      }),
    );
  });

  it('keeps read access but hides edit and membership controls for a member assigned no task', async () => {
    fixture(undefined, another);
    mount(taskPath);
    expect(await screen.findByRole('heading', { name: 'Review draft' })).toBeVisible();
    expect(await screen.findByText('Original note')).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Save changes' })).toBeNull();
    expect(screen.queryByLabelText('Assignee')).toBeNull();
  });

  it('keeps dirty fields across a racing 409 and waits for a fresh explicit submit', async () => {
    let latest = original;
    const patches = vi.fn();
    fixture((path, init) => {
      if (path !== taskApi) return;
      if (init?.method !== 'PATCH') return json(latest);
      const body = JSON.parse(String(init.body));
      patches(body);
      if (body.version === 1) {
        latest = { ...original, title: 'Renamed elsewhere', version: 2 };
        return json({ status: 409, title: 'Conflict' }, 409);
      }
      latest = { ...latest, ...body, version: 3 };
      return json(latest);
    });
    const user = mount(taskPath);
    const notes = await screen.findByLabelText('Notes');
    await user.clear(notes);
    await user.type(notes, 'My draft');
    await user.click(screen.getByRole('button', { name: 'Save changes' }));
    expect(await screen.findByText(/this task changed/i)).toBeVisible();
    expect(screen.getByLabelText('Notes')).toHaveValue('My draft');
    expect(patches.mock.calls).toEqual([[{ notes: 'My draft', version: 1 }]]);
    await user.click(screen.getByRole('button', { name: 'Keep my edits' }));
    expect(screen.getByLabelText('Task title')).toHaveValue('Renamed elsewhere');
    expect(patches).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole('button', { name: 'Save changes' }));
    await waitFor(() =>
      expect(patches).toHaveBeenLastCalledWith({ notes: 'My draft', version: 2 }),
    );
  });

  it('removes a revoked list and its open draft after focus, even with an older summary', async () => {
    let revoked = false;
    fixture((path) =>
      path === listApi && revoked ? json({ status: 404, title: 'Not found' }, 404) : undefined,
    );
    const user = mount(taskPath);
    await user.type(await screen.findByLabelText('Notes'), 'In-memory draft');
    revoked = true;
    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    try {
      expect(await screen.findByText('This list is unavailable.')).toBeVisible();
      expect(screen.queryByText('Launch checklist')).toBeNull();
      expect(screen.queryByDisplayValue(/In-memory draft/)).toBeNull();
    } finally {
      focusManager.setFocused(undefined);
    }
  });

  it('tracks a revoke confirmation using the list revision and rereads the roster', async () => {
    let current = details;
    const remove = vi.fn();
    fixture((path, init) => {
      if (path === listApi) return json(current);
      if (path === `${listApi}/members/${another}` && init?.method === 'DELETE') {
        remove();
        current = { ...current, version: 2, members: members.slice(0, 1) };
        return json(current);
      }
    });
    const user = mount(listPath);
    await user.click(await screen.findByRole('button', { name: 'Members' }));
    await user.click(screen.getByRole('button', { name: 'Remove access for member@example.test' }));
    expect(screen.getByText(/open and completed tasks will be reassigned/i)).toBeVisible();
    expect(remove).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: /^remove access$/i }));
    expect(await screen.findByText('Access removed.')).toBeVisible();
    expect(screen.queryByText('member@example.test')).toBeNull();
    expect(remove).toHaveBeenCalledTimes(1);
    const calls = vi.mocked(globalThis.fetch).mock.calls;
    expect(
      calls.some(
        ([url, init]) =>
          String(url).endsWith(`/members/${another}?version=1`) && init?.method === 'DELETE',
      ),
    ).toBe(true);
  });

  it('withholds parent detail, rows and roster immediately after a raced task denial', async () => {
    let finishTask: (value: Response) => void = () => undefined;
    let finishParent: (value: Response) => void = () => undefined;
    let parentReads = 0;
    const recheck = vi.fn();
    fixture((path) => {
      if (path === taskApi)
        return new Promise((resolve) => {
          finishTask = resolve;
        });
      if (path === `${listApi}/tasks`)
        return json({ items: [{ ...original, title: 'Private sibling task' }], next_cursor: null });
      if (path === listApi && ++parentReads > 1) {
        recheck();
        return new Promise((resolve) => {
          finishParent = resolve;
        });
      }
    });
    const user = mount(taskPath);
    await user.click(await screen.findByRole('button', { name: 'Members' }));
    expect(screen.getByText('member@example.test')).toBeVisible();
    expect(await screen.findByText('Private sibling task')).toBeVisible();

    act(() => finishTask(json({ status: 404, title: 'Not found' }, 404)));
    await waitFor(() => expect(recheck).toHaveBeenCalledTimes(1));
    expect(screen.queryByText('Launch checklist')).toBeNull();
    expect(screen.queryByText('Private sibling task')).toBeNull();
    expect(screen.queryByText('member@example.test')).toBeNull();

    act(() => finishParent(json({ status: 404, title: 'Not found' }, 404)));
    expect(await screen.findByText('This list is unavailable.')).toBeVisible();
    expect(screen.queryByText('Launch checklist')).toBeNull();
  });

  it('restores an authorized parent after independently confirming a wrong task link', async () => {
    let parentReads = 0;
    fixture((path) => {
      if (path === taskApi) return json({ status: 404, title: 'Unknown task' }, 404);
      if (path === listApi) {
        parentReads++;
        return json(parentReads === 1 ? details : { ...details, name: 'Latest authorized name' });
      }
    });
    mount(taskPath);
    expect(await screen.findByText('This task is unavailable.')).toBeVisible();
    expect(screen.getByRole('heading', { name: 'Latest authorized name' })).toBeVisible();
    expect(screen.queryByText('Unknown task')).toBeNull();
    expect(parentReads).toBe(2);
  });

  it('keeps every denied list out of the mounted cached directory', async () => {
    const secondId = '6a130eb5-4139-445e-b5bf-8cfa445cae58';
    fixture((path) => {
      if (path === '/task-lists') {
        return json({
          items: [list, { ...list, id: secondId, name: 'Second team' }],
          next_cursor: null,
        });
      }
      if (path === listApi || path === `/task-lists/${secondId}`) {
        return json({ status: 404, title: 'Not found' }, 404);
      }
    });
    const user = mount(indexPath);
    await user.click(await screen.findByRole('link', { name: /Launch checklist/ }));
    expect(await screen.findByText('This list is unavailable.')).toBeVisible();
    expect(screen.queryByRole('link', { name: /Launch checklist/ })).toBeNull();

    await user.click(screen.getByRole('link', { name: /Second team/ }));
    expect(await screen.findByText('This list is unavailable.')).toBeVisible();
    expect(screen.queryByRole('link', { name: /Second team/ })).toBeNull();
    expect(screen.queryByRole('link', { name: /Launch checklist/ })).toBeNull();
  });

  it('clears a draft across principals and withholds the prior identity while rechecking', async () => {
    let resolve: (response: Response) => void = () => undefined;
    fixture((path, init) => {
      const account = new Headers(init?.headers).get('Authorization');
      if (path === listApi && account === 'Bearer new-account')
        return new Promise((done) => {
          resolve = done;
        });
    });
    const user = mount(taskPath);
    await user.type(await screen.findByLabelText('Notes'), 'private in-memory draft');
    act(() => {
      setAccessToken('new-account');
    });
    expect(screen.queryByDisplayValue(/private in-memory draft/)).toBeNull();
    expect(screen.queryByRole('heading', { name: 'Review draft' })).toBeNull();
    act(() => {
      resolve(json({ status: 404, title: 'Not found' }, 404));
    });
    expect(await screen.findByText('This list is unavailable.')).toBeVisible();
  });
});
