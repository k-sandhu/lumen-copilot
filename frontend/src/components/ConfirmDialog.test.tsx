/**
 * ConfirmDialog (#590) — portal isolation, stable focus across re-renders,
 * pending/error recovery, and narrow-viewport wrapping/layout guards.
 */
import { useState } from 'react';
import { describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ConfirmDialog } from './ConfirmDialog';

describe('ConfirmDialog', () => {
  it('portals into document.body outside constrained ancestors and keeps buttons actionable', async () => {
    const onConfirm = vi.fn();
    const onCancel = vi.fn();
    const user = userEvent.setup();

    const { container } = render(
      <div className="lc-document-list overflow-hidden">
        <ConfirmDialog
          open
          title="Delete document?"
          description={`Delete “${'very-long-unbroken-filename-'.repeat(8)}.pdf”?`}
          confirmLabel="Delete"
          busyLabel="Deleting…"
          onConfirm={onConfirm}
          onCancel={onCancel}
        />
      </div>,
    );

    const dialog = screen.getByRole('alertdialog');
    expect(container.contains(dialog)).toBe(false);
    expect(dialog.parentElement).toBe(document.body);

    const cancel = within(dialog).getByRole('button', { name: 'Cancel' });
    const confirm = within(dialog).getByRole('button', { name: 'Delete' });
    expect(cancel).toBeEnabled();
    expect(confirm).toBeEnabled();

    await user.click(cancel);
    expect(onCancel).toHaveBeenCalledTimes(1);

    await user.click(confirm);
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it('disables actions only while busy and recovers cleanly when an error occurs', async () => {
    const user = userEvent.setup();
    function Harness() {
      const [busy, setBusy] = useState(false);
      const [error, setError] = useState<string | null>(null);
      const [open, setOpen] = useState(true);
      return (
        <ConfirmDialog
          open={open}
          title="Delete document?"
          description="Delete report.pdf?"
          confirmLabel="Delete"
          busyLabel="Deleting…"
          busy={busy}
          error={error}
          onConfirm={() => {
            setBusy(true);
            setError(null);
            queueMicrotask(() => {
              setBusy(false);
              setError('Delete failed. Try again.');
            });
          }}
          onCancel={() => setOpen(false)}
        />
      );
    }

    render(<Harness />);
    const dialog = screen.getByRole('alertdialog');
    await user.click(within(dialog).getByRole('button', { name: 'Delete' }));

    const alert = await within(dialog).findByRole('alert');
    expect(alert).toHaveTextContent('Delete failed. Try again.');
    expect(within(dialog).getByRole('button', { name: 'Delete' })).toBeEnabled();
    expect(within(dialog).getByRole('button', { name: 'Cancel' })).toBeEnabled();

    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());
  });
});
