import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { AuditRow, type AuditEvent } from './AuditRow';

const EVENT: AuditEvent = {
  id: 'evt_9f3a',
  kind: 'answer',
  action: 'Answered: Q3 revenue by region',
  detail: 'dana@acme · Assistant',
  time: '14:02:11',
};

describe('AuditRow', () => {
  it('renders the id, action, detail, and time', () => {
    render(<AuditRow event={EVENT} />);
    expect(screen.getByText('evt_9f3a')).toBeInTheDocument();
    expect(screen.getByText('Answered: Q3 revenue by region')).toBeInTheDocument();
    expect(screen.getByText('dana@acme · Assistant')).toBeInTheDocument();
    expect(screen.getByText('14:02:11')).toBeInTheDocument();
  });

  it('is an accessible button naming the event', () => {
    render(<AuditRow event={EVENT} />);
    expect(
      screen.getByRole('button', { name: /audit event evt_9f3a: answered/i }),
    ).toBeInTheDocument();
  });

  it('announces actor, decision, resource, and time — not just the action (#366)', () => {
    render(<AuditRow event={EVENT} />);
    // The accessible name carries every field, comma-separated, so assistive
    // tech never hears "Answered…" with the actor line silently dropped.
    expect(
      screen.getByRole('button', {
        name: 'Audit event evt_9f3a: Answered: Q3 revenue by region, dana@acme, Assistant, 14:02:11',
      }),
    ).toBeInTheDocument();
  });

  it('never concatenates adjacent fields in the row text (#366)', () => {
    render(
      <AuditRow
        event={{
          id: 'evt_1',
          kind: 'access',
          action: 'Signed in',
          detail: 'b4f57114 · allowed',
          time: '10:00',
        }}
      />,
    );
    const text = screen.getByRole('button').textContent ?? '';
    // Each field is separated by whitespace in the DOM text (copy/paste,
    // accessibility snapshots, text extraction) — no "Signed inb4f57114".
    expect(text).not.toContain('Signed inb4f57114');
    expect(text).toMatch(/evt_1\s+Signed in\s+b4f57114 · allowed\s+10:00/);
  });

  it('lays the action and detail out on separate lines (#366)', () => {
    // Vitest runs with css:false, so pin the stylesheet rule directly: the two
    // spans are inline by default and would otherwise run together visually.
    const css = readFileSync(
      resolve(dirname(fileURLToPath(import.meta.url)), '../styles/ui-kit.css'),
      'utf8',
    );
    const rule = (selector: string): string =>
      css.match(new RegExp(`\\${selector}\\s*\\{([^}]*)\\}`))?.[1] ?? '';
    expect(rule('.lc-audit__action')).toMatch(/display:\s*block/);
    expect(rule('.lc-audit__sub')).toMatch(/display:\s*block/);
  });

  it('calls onSelect with the event when activated', async () => {
    const onSelect = vi.fn();
    const user = userEvent.setup();
    render(<AuditRow event={EVENT} onSelect={onSelect} />);
    await user.click(screen.getByRole('button'));
    expect(onSelect).toHaveBeenCalledWith(EVENT);
  });
});
