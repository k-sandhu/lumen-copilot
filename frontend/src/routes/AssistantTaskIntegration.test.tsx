import { cleanup, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import { clearAccessToken, setAccessToken } from '@/api';
import { EmbeddedTasks } from '@/features/tasks/EmbeddedTasks';
import { renderWithQuery } from '@/test/renderWithQuery';
import { AssistantWorkspaceLayout } from './AssistantWorkspaceLayout';

const time = '2026-12-11T10:00:00Z';
const owner = 'account-1';
const list = {
  id: 'authorized-list',
  name: 'Team checklist',
  kind: 'team',
  owner_id: owner,
  version: 1,
  created_at: time,
};
const person = { id: owner, email: 'owner@example.test' };
const task = {
  id: 'record-1',
  list_id: list.id,
  title: 'Review checklist',
  notes: 'Original',
  assignee_id: owner,
  due_date: null,
  completed_at: null,
  created_at: time,
  updated_at: time,
  version: 1,
};

function Path() {
  return <span data-testid="assistant-location">{useLocation().pathname}</span>;
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  clearAccessToken();
});

it('selects and edits an authorized task beside the same conversation without duplicate reads', async () => {
  setAccessToken('token');
  const fetch = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
    const path = new URL(String(input), 'https://fixture.test').pathname;
    const records = new Map<string, unknown>([
      ['/api/v1/auth/me', { ...person, roles: ['member'] }],
      ['/api/v1/task-lists', { items: [list], next_cursor: null }],
      [`/api/v1/task-lists/${list.id}`, { ...list, members: [person] }],
      [`/api/v1/task-lists/${list.id}/tasks`, { items: [task], next_cursor: null }],
      [`/api/v1/task-lists/${list.id}/tasks/${task.id}`, task],
    ]);
    const body = records.get(path);
    return new Response(JSON.stringify(body ?? {}), { status: body ? 200 : 404 });
  });
  renderWithQuery(
    <MemoryRouter initialEntries={['/c/current-session']}>
      <Path />
      <AssistantWorkspaceLayout Tasks={EmbeddedTasks}>
        <textarea aria-label="Message" defaultValue="My question" />
      </AssistantWorkspaceLayout>
    </MemoryRouter>,
  );
  const user = userEvent.setup();
  expect(fetch).not.toHaveBeenCalled();
  const opener = screen.getByRole('button', { name: 'Open Tasks beside Assistant' });
  await user.click(opener);
  const pane = screen.getByRole('complementary', { name: 'Tasks beside Assistant' });
  await user.click(await within(pane).findByRole('link', { name: /team checklist/i }));
  await user.click(await within(pane).findByRole('link', { name: /review checklist/i }));
  expect(screen.getByTestId('assistant-location')).toHaveTextContent(/^\/c\/current-session$/);
  expect(screen.getByRole('textbox', { name: 'Message' })).toHaveValue('My question');

  const notes = await within(pane).findByRole('textbox', { name: 'Notes' });
  const detailPath = `/task-lists/${list.id}/tasks/${task.id}`;
  expect(fetch.mock.calls.filter(([input]) => String(input).endsWith(detailPath))).toHaveLength(1);
  await user.type(notes, ' and a draft');
  await user.click(within(pane).getByRole('button', { name: 'Close Tasks beside Assistant' }));
  expect(screen.queryByRole('textbox', { name: 'Notes' })).toBeNull();
  await user.click(opener);
  expect(await within(pane).findByRole('textbox', { name: 'Notes' })).toBe(notes);
  expect(notes).toHaveValue('Original and a draft');
});
