import { useState } from 'react';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { AssistantWorkspaceLayout, type AssistantTaskPaneProps } from './AssistantWorkspaceLayout';

function FixtureEditor({ active }: AssistantTaskPaneProps) {
  const [draft, setDraft] = useState('');
  return (
    <label>
      Task notes
      <input
        value={draft}
        onChange={(event) => setDraft(event.target.value)}
        data-active={active}
      />
    </label>
  );
}

afterEach(() => vi.restoreAllMocks());

describe('Assistant work area', () => {
  it('opens an editor on demand and preserves both drafts when closed and restored', async () => {
    const user = userEvent.setup();
    render(
      <AssistantWorkspaceLayout Tasks={FixtureEditor}>
        <textarea aria-label="Message" defaultValue="Unsent question" />
      </AssistantWorkspaceLayout>,
    );
    expect(screen.queryByLabelText('Task notes')).toBeNull();
    const opener = screen.getByRole('button', { name: 'Open Tasks beside Assistant' });
    await user.click(opener);
    const panel = screen.getByRole('complementary', { name: 'Tasks beside Assistant' });
    const close = within(panel).getByRole('button', { name: 'Close Tasks beside Assistant' });
    await waitFor(() => expect(close).toHaveFocus());
    const draft = within(panel).getByRole('textbox', { name: 'Task notes' });
    await user.type(draft, 'Unsent task note');
    expect(screen.getByRole('textbox', { name: 'Message' })).toBeVisible();

    await user.click(close);
    expect(opener).toHaveFocus();
    expect(screen.queryByRole('textbox', { name: 'Task notes' })).toBeNull();
    expect(draft).toHaveAttribute('data-active', 'false');
    await user.click(opener);
    expect(screen.getByRole('textbox', { name: 'Task notes' })).toBe(draft);
    expect(draft).toHaveValue('Unsent task note');
    expect(screen.getByRole('textbox', { name: 'Message' })).toHaveValue('Unsent question');
  });

  it('uses a focused mobile sheet and returns to the conversation on Escape', async () => {
    const original = window.matchMedia.bind(window);
    vi.spyOn(window, 'matchMedia').mockImplementation((query) =>
      query === '(max-width: 880px)' ? { ...original(query), matches: true } : original(query),
    );
    const user = userEvent.setup();
    render(
      <AssistantWorkspaceLayout Tasks={FixtureEditor}>
        <textarea aria-label="Message" />
      </AssistantWorkspaceLayout>,
    );
    const opener = screen.getByRole('button', { name: 'Open Tasks beside Assistant' });
    await user.click(opener);
    const sheet = screen.getByRole('dialog', { name: 'Tasks beside Assistant' });
    const close = within(sheet).getByRole('button', { name: 'Close Tasks beside Assistant' });
    await waitFor(() => expect(close).toHaveFocus());
    expect(screen.queryByRole('textbox', { name: 'Message' })).toBeNull();
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog', { name: 'Tasks beside Assistant' })).toBeNull();
    expect(opener).toHaveFocus();
    expect(screen.getByRole('textbox', { name: 'Message' })).toBeVisible();
  });
});
