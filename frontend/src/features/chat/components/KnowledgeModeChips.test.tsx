/**
 * KnowledgeModeChips (#89): the grounding-scope trust signal on the composer.
 * "Company sources" is the default; "Selected spaces" is disabled until a
 * collection scope is supplied (we never imply an unwired capability), and the
 * group is keyboard-accessible.
 */
import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { KnowledgeModeChips } from './KnowledgeModeChips';

describe('KnowledgeModeChips', () => {
  it('marks the active mode via aria-pressed', () => {
    render(<KnowledgeModeChips value="company" onChange={() => {}} />);
    expect(screen.getByRole('button', { name: /company sources/i })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    expect(screen.getByRole('button', { name: /selected spaces/i })).toHaveAttribute(
      'aria-pressed',
      'false',
    );
  });

  it('disables "Selected spaces" until a space scope is available', () => {
    render(<KnowledgeModeChips value="company" onChange={() => {}} />);
    const selected = screen.getByRole('button', { name: /selected spaces/i });
    expect(selected).toBeDisabled();
    expect(selected).toHaveAttribute('title', 'Choose a space to narrow the answer');
  });

  it('enables "Selected spaces" and changes mode when a scope is available', async () => {
    const onChange = vi.fn();
    const user = userEvent.setup();
    render(<KnowledgeModeChips value="company" onChange={onChange} selectedAvailable />);
    const selected = screen.getByRole('button', { name: /selected spaces/i });
    expect(selected).not.toBeDisabled();
    expect(selected).toHaveAttribute('title', 'Restrict the answer to specific spaces');
    await user.click(selected);
    expect(onChange).toHaveBeenCalledWith('selected');
  });

  it('disables the whole group while streaming', () => {
    render(<KnowledgeModeChips value="company" onChange={() => {}} selectedAvailable disabled />);
    expect(screen.getByRole('button', { name: /company sources/i })).toBeDisabled();
    const selected = screen.getByRole('button', { name: /selected spaces/i });
    expect(selected).toBeDisabled();
  });
});
