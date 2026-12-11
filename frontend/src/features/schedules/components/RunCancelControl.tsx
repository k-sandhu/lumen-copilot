/**
 * RunCancelControl (#376) — the owner's Cancel on a **queued** or **running** run's
 * detail, so a run stuck behind a stopped worker is never a dead end. Two-step:
 * "Cancel run" opens an inline confirm (cancel is permanent — the run closes as
 * cancelled and produces no output), "Yes, cancel run" sends it, "Keep run" backs
 * out without a request. Every async state is surfaced: pending (the confirm is
 * busy + disabled so a double-click can't fire twice) and error (inline, with a 409
 * meaning the run already finished — the detail is refetched by the mutation hook).
 *
 * An escalated run is cancelled from EscalationActions instead; a finished run
 * renders no control. Server-state via the slice hook (the ONLY backend caller is
 * `@/api`).
 */
import { useId, useState } from 'react';
import type { Run } from '@/api';
import { ApiError } from '@/api';
import { Icon } from '@/ui';
import { useCancelRun } from '../model/queries';

function cancelError(error: unknown): string | null {
  if (!error) return null;
  if (error instanceof ApiError) {
    if (error.status === 409) return 'This run already finished — it can no longer be cancelled.';
    if (error.status === 404) return 'This run is no longer available.';
    return error.problem?.detail ?? error.problem?.title ?? 'Couldn’t cancel the run. Try again.';
  }
  return 'Couldn’t cancel the run. Try again.';
}

export function RunCancelControl({ run }: { run: Run }) {
  const cancel = useCancelRun();
  const [confirming, setConfirming] = useState(false);
  const promptId = useId();
  const error = cancelError(cancel.error);

  return (
    <div className="space-y-2">
      {confirming ? (
        <div
          role="group"
          aria-labelledby={promptId}
          className="space-y-2 rounded-lg border border-danger/40 bg-danger/5 p-3"
        >
          <p id={promptId} className="text-sm font-medium">
            Cancel this run?
          </p>
          <p className="text-xs text-foreground-muted">
            It closes as cancelled and won’t produce output. A step already in progress isn’t
            undone.
          </p>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => cancel.mutate(run.id)}
              disabled={cancel.isPending}
              className="inline-flex items-center gap-1.5 rounded-md bg-danger px-3 py-1.5 text-sm font-medium text-white hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-danger disabled:opacity-60"
            >
              <Icon name="x" className="shrink-0" />
              {cancel.isPending ? 'Cancelling…' : 'Yes, cancel run'}
            </button>
            <button
              type="button"
              onClick={() => {
                setConfirming(false);
                cancel.reset();
              }}
              disabled={cancel.isPending}
              className="inline-flex items-center gap-1.5 rounded-md border border-border px-3 py-1.5 text-sm font-medium hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-60"
            >
              Keep run
            </button>
          </div>
        </div>
      ) : (
        <button
          type="button"
          onClick={() => setConfirming(true)}
          className="inline-flex items-center gap-1.5 rounded-md border border-danger/50 px-3 py-1.5 text-sm font-medium text-danger hover:bg-danger/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-danger"
        >
          <Icon name="x" className="shrink-0" />
          Cancel run
        </button>
      )}

      {error ? (
        <p role="alert" className="text-xs text-danger">
          {error}
        </p>
      ) : null}
    </div>
  );
}
