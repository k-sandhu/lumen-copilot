import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it } from 'vitest';
import { SkillGuide } from './SkillGuide';

describe('Built-in skill guide', () => {
  it('searches the public catalog and can inspect a pinned version', async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <SkillGuide />
      </MemoryRouter>,
    );
    expect(screen.getByRole('heading', { name: 'Built-in skills' })).toBeVisible();
    const search = screen.getByRole('searchbox', { name: 'Search skills' });
    await user.type(search, 'Root-cause analysis');
    expect(screen.queryByText('Evidence brief', { exact: true })).not.toBeInTheDocument();
    await user.click(screen.getByText('Root-cause analysis', { exact: true }));
    expect(screen.getByText('/skill root-cause@1', { exact: true })).toBeVisible();
    await user.clear(search);
    await user.type(search, 'no-match-in-public-guide');
    expect(screen.getByText('No skills match your search.')).toBeVisible();
  });
});
