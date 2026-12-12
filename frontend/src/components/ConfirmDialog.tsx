/**
 * ConfirmDialog (#27) — a small modal confirm for destructive actions. Shared
 * across features (Sources remove, Documents/Collections delete; #166) — the one
 * focus-managed confirm the app standardizes on, so destructive deletes don't fall
 * back to native `window.confirm`.
 *
 * A11y: role="alertdialog" aria-modal, labelled + described; focus moves to the
 * confirm (or cancel) button on open and is restored on close; Escape and backdrop dismiss.
 */
import { useCallback, useEffect, useId, useRef, type RefObject } from 'react';
import { createPortal } from 'react-dom';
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
  /** Explicit focus target to restore when closing (e.g. adjacent row after delete). */
  restoreFocus?: RefObject<HTMLElement | null>;
  /** Fallback focus target when the opener is no longer connected to the DOM. */
  fallbackFocus?: RefObject<HTMLElement | null>;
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
  restoreFocus,
  fallbackFocus,
  onConfirm,
  onCancel,
}: ConfirmDialogProps) {
  const titleId = useId();
  const descId = useId();
  const dialogRef = useRef<HTMLDivElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);
  const confirmRef = useRef<HTMLButtonElement>(null);
  const wasBusyRef = useRef(false);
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

  const primaryFocusRef = initialFocus === 'cancel' ? cancelRef : confirmRef;

  useFocusTrap(open, dialogRef, handleEscape, {
    initialFocus: primaryFocusRef,
    restoreFocus,
    fallbackFocus,
  });

  // When a busy action settles with an error and buttons re-enable, reclaim
  // focus inside the dialog if disabling the focused button dropped focus to
  // document.body or the backdrop container.
  useEffect(() => {
    if (open && wasBusyRef.current && !busy) {
      const container = dialogRef.current;
      const active = document.activeElement;
      if (container && (!active || active === document.body || active === container)) {
        (confirmRef.current ?? cancelRef.current)?.focus();
      }
    }
    wasBusyRef.current = open && busy;
  }, [open, busy]);

  if (!open) return null;

  const handleCancelClick = () => {
    if (busy) return;
    onCancel();
  };

  const handleConfirmClick = () => {
    if (busy || confirmationDisabled) return;
    onConfirm();
  };

  const dialog = (
    <div
      ref={dialogRef}
      role="alertdialog"
      aria-modal="true"
      aria-busy={busy || undefined}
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
      <div className="flex max-h-[calc(100dvh-2rem)] w-full max-w-sm flex-col overflow-hidden rounded-xl border border-border bg-surface text-left whitespace-normal shadow-xl">
        <div className="min-h-0 flex-1 space-y-2 overflow-y-auto px-5 py-4">
          <h2 id={titleId} className="text-sm font-semibold [overflow-wrap:anywhere]">
            {title}
          </h2>
          <p id={descId} className="text-sm text-foreground-muted [overflow-wrap:anywhere]">
            {description}
          </p>
          <span role="status" aria-live="polite" className="sr-only">
            {busy ? busyLabel : ''}
          </span>
          {error ? (
            <p
              role="alert"
              className="rounded-md bg-danger/10 px-2 py-1.5 text-sm text-danger [overflow-wrap:anywhere]"
            >
              {error}
            </p>
          ) : null}
        </div>
        <div className="flex shrink-0 items-center justify-end gap-2 border-t border-border px-5 py-3">
          <button
            ref={cancelRef}
            type="button"
            onClick={handleCancelClick}
            disabled={busy}
            className="min-h-[2.25rem] rounded-md border border-border px-3 py-1.5 text-sm hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-50"
          >
            {cancelLabel}
          </button>
          <button
            ref={confirmRef}
            type="button"
            onClick={handleConfirmClick}
            disabled={busy || confirmationDisabled}
            className={`min-h-[2.25rem] rounded-md px-3 py-1.5 text-sm font-medium hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 disabled:opacity-60 ${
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

  // Portal to document.body so ancestor CSS containment (`container-type`),
  // `overflow: hidden`, or table cell styles can never trap or clip fixed
  // modal controls (#590).
  if (typeof document !== 'undefined' && document.body) {
    return createPortal(dialog, document.body);
  }
  return dialog;
}
