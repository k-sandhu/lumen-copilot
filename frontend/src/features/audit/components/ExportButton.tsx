/**
 * ExportButton (#121, #588) — a CLIENT-SIDE CSV export of the events currently
 * on screen. It serializes the page the api/ boundary already returned (no
 * extra request; the frozen contract has no server export endpoint) and hands
 * the browser exactly one download via a temporary object URL + anchor.
 *
 * The export is observable (#588): the button shows a pending state while the
 * file is prepared, a polite live region announces success with the filename
 * and row count, and a failure (e.g. the browser refusing the object URL)
 * renders an alert with a Retry. Its scope — "the N events shown on this page"
 * — is exposed as the button's accessible description so nobody mistakes it
 * for a full-trail export. The object URL is revoked once, AFTER the download
 * was handed off (revoking synchronously after `click()` can cancel the
 * download in some browsers), or on unmount.
 *
 * The wireframe's "signed CSV" affordance is intentionally a plain CSV — the
 * MVP backend exposes no signing, so we don't claim one (#121 honesty guard).
 */
import { useCallback, useEffect, useId, useRef, useState } from 'react';
import type { AuditEvent } from '@/api';
import { Icon } from '@/ui';
import { eventsToCsv } from '../model/metrics';

interface ExportButtonProps {
  events: readonly AuditEvent[];
}

/**
 * How long the object URL outlives the anchor click. Long enough for every
 * browser to have started reading the blob; short enough not to leak it.
 */
export const EXPORT_REVOKE_DELAY_MS = 30_000;

type ExportState =
  | { kind: 'idle' }
  | { kind: 'pending' }
  | { kind: 'success'; filename: string; count: number }
  | { kind: 'error' };

/**
 * A deterministic, collision-resistant, path-safe filename stamped in UTC
 * (`lumen-audit-YYYY-MM-DD-HH-MM-SS.csv`) — never derived from event content.
 */
function exportFilename(now: Date): string {
  const stamp = now.toISOString().slice(0, 19).replace(/[:T]/g, '-');
  return `lumen-audit-${stamp}.csv`;
}

function plural(count: number): string {
  return `${count} event${count === 1 ? '' : 's'}`;
}

export function ExportButton({ events }: ExportButtonProps) {
  const [state, setState] = useState<ExportState>({ kind: 'idle' });
  const descriptionId = useId();
  // The live object URL awaiting revocation, and its scheduled revoke timer.
  const pendingUrl = useRef<{ url: string; timer: number } | null>(null);
  // Synchronous re-entrancy guard: a double click must not export twice even
  // before React re-renders the disabled button.
  const inFlight = useRef(false);

  const revokePending = useCallback((): void => {
    const pending = pendingUrl.current;
    if (!pending) return;
    window.clearTimeout(pending.timer);
    URL.revokeObjectURL(pending.url);
    pendingUrl.current = null;
  }, []);

  useEffect(() => revokePending, [revokePending]);

  const pending = state.kind === 'pending';
  const disabled = events.length === 0 || pending;

  const onExport = (): void => {
    if (events.length === 0 || inFlight.current) return;
    inFlight.current = true;
    setState({ kind: 'pending' });
    const snapshot = [...events];
    // Defer to the next task so the pending state paints before the
    // (synchronous) serialization of the page runs.
    window.setTimeout(() => {
      try {
        const filename = exportFilename(new Date());
        const blob = new Blob([eventsToCsv(snapshot)], { type: 'text/csv;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        revokePending();
        pendingUrl.current = {
          url,
          timer: window.setTimeout(revokePending, EXPORT_REVOKE_DELAY_MS),
        };
        const a = document.createElement('a');
        a.href = url;
        a.download = filename;
        a.rel = 'noopener';
        a.style.display = 'none';
        document.body.appendChild(a);
        try {
          a.click();
        } finally {
          a.remove();
        }
        setState({ kind: 'success', filename, count: snapshot.length });
      } catch {
        revokePending();
        setState({ kind: 'error' });
      } finally {
        inFlight.current = false;
      }
    }, 0);
  };

  return (
    <div className="flex flex-wrap items-center gap-2">
      <button
        type="button"
        onClick={onExport}
        disabled={disabled}
        aria-busy={pending}
        aria-describedby={descriptionId}
        className="inline-flex items-center gap-1.5 rounded-md border border-border bg-surface px-3 py-1.5 text-sm font-medium hover:bg-surface-muted disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
      >
        <Icon name="arrow-up-right" />
        {pending ? 'Exporting…' : 'Export CSV'}
      </button>
      <span id={descriptionId} className="sr-only">
        {events.length === 0
          ? 'No events on this page to export.'
          : `Downloads the ${plural(events.length)} shown on this page as a CSV file.`}
      </span>
      {/* Always mounted so screen readers announce the change, not the mount. */}
      <p role="status" aria-live="polite" className="text-xs text-foreground-muted">
        {state.kind === 'success' ? `Exported ${plural(state.count)} to ${state.filename}` : ''}
      </p>
      {state.kind === 'error' ? (
        <p role="alert" className="flex items-center gap-2 text-xs text-danger">
          <Icon name="alert-triangle" />
          Couldn’t export the CSV — the download could not be started.
          <button
            type="button"
            onClick={onExport}
            className="rounded-md border border-border bg-surface px-2 py-0.5 text-xs font-medium text-foreground hover:bg-surface-muted"
          >
            Retry
          </button>
        </p>
      ) : null}
    </div>
  );
}
