/**
 * ConfirmDialog (#27) — a small modal confirm for destructive actions. Shared
 * across features (Sources remove, Documents/Collections delete; #166) — the one
 * focus-managed confirm the app standardizes on, so destructive deletes don't fall
 * back to native `window.confirm`.
 *
 * A11y: role="alertdialog" aria-modal, labelled + described; focus moves to the
 * confirm button on open and is restored on close; Escape and backdrop dismiss.
 */
import { useCallback, useId, useRef } from 'react';
import { useFocusTrap } from '@/lib/useFocusTrap';

interface ConfirmDialogProps {
  open: boolean;
  title: string;
  description: string;
  confirmLabel: string;
  /** Label shown on the dismiss button (defaults to `"Cancel"`). */
  cancelLabel?: string;
  tone?: 'primary' | 'danger';
  /** Which button receives initial focus on open (defaults to `'confirm'`). */
  initialFocus?: 'confirm' | 'cancel';
  confirmationDisabled?: boolean;
  /** Disable buttons + show a pending label while the action runs. */
  busy?: boolean;
  /** Label shown on the confirm button while `busy` (e.g. "Deleting…"). */
  busyLabel?: string;
  /**
   * A failure from the confirmed action, rendered INSIDE the dialog as a live
   * alert so the outcome is never silently discarded (e.g. a 403 on an
   * admin-gated delete). The caller keeps the dialog open on error and passes
   * the mapped human message here; Cancel stays available.
   */
  error?: string | null;
  onConfirm: () => void;
  onCancel: () => void;
}

export function ConfirmDialog({
  open,
  title,
  description,
  confirmLabel,
  cancelLabel = 'Cancel',
  tone = 'danger',
  initialFocus = 'confirm',
  confirmationDisabled = false,
  busy = false,
  busyLabel = 'Removing…',
  error = null,
  onConfirm,
  onCancel,
}: ConfirmDialogProps) {
  const titleId = useId();
  const descId = useId();
  const dialogRef = useRef<HTMLDivElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);
  const confirmRef = useRef<HTMLButtonElement>(null);
  const busyRef = useRef(busy);
  busyRef.current = busy;
  const onCancelRef = useRef(onCancel);
  onCancelRef.current = onCancel;

  // Keep the Escape callback referentially stable so re-renders (e.g. `busy` or
  // `error` changing while open) do not tear down the trap or yank focus back to
  // the opener before the dialog closes. Escape is gated on `busy` so it can't
  // cancel mid-action.
  const handleEscape = useCallback(() => {
    if (!busyRef.current) onCancelRef.current();
  }, []);

  useFocusTrap(open, dialogRef, handleEscape, {
    initialFocus: initialFocus === 'cancel' ? cancelRef : confirmRef,
  });

  if (!open) return null;

  return (
    <div
      ref={dialogRef}
      role="alertdialog"
      aria-modal="true"
      aria-labelledby={titleId}
      aria-describedby={descId}
      // Programmatically focusable so the focus-trap's zero-focusable fallback
      // (`container.focus()`) works while both buttons are disabled (`busy`).
      tabIndex={-1}
      className="fixed inset-0 z-[60] flex items-center justify-center bg-black/50 p-4"
      onKeyDown={(event) => {
        if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
          event.preventDefault();
          event.stopPropagation();
        }
      }}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !busy) onCancel();
      }}
    >
      <div className="w-full max-w-sm overflow-hidden rounded-xl border border-border bg-surface shadow-xl">
        <div className="space-y-2 px-5 py-4">
          <h2 id={titleId} className="text-sm font-semibold">
            {title}
          </h2>
          <p id={descId} className="text-sm text-foreground-muted">
            {description}
          </p>
          {error ? (
            <p role="alert" className="rounded-md bg-danger/10 px-2 py-1.5 text-sm text-danger">
              {error}
            </p>
          ) : null}
        </div>
        <div className="flex items-center justify-end gap-2 border-t border-border px-5 py-3">
          <button
            ref={cancelRef}
            type="button"
            onClick={onCancel}
            disabled={busy}
            className="rounded-md border border-border px-3 py-1.5 text-sm hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-50"
          >
            {cancelLabel}
          </button>
          <button
            ref={confirmRef}
            type="button"
            onClick={onConfirm}
            disabled={busy || confirmationDisabled}
            className={`rounded-md px-3 py-1.5 text-sm font-medium hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 disabled:opacity-60 ${
              tone === 'danger'
                ? 'bg-danger text-white focus-visible:ring-danger'
                : 'bg-accent text-[var(--accent-contrast)] focus-visible:ring-accent'
            }`}
          >
            {busy ? busyLabel : confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
