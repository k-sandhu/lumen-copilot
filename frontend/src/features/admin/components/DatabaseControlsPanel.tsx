import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  ApiError,
  changeDatabaseControl,
  listDatabaseControls,
  type DatabaseControl,
  type DatabaseControlChange,
  type DatabaseControls,
} from '@/api';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { usePrincipalAbortScope } from '@/lib/usePrincipalAbortScope';
import { ADMIN_PANEL_CAPABILITIES } from '../model/panelCapabilities';
import { PanelBody, PanelCapabilityBadge } from './PanelState';

const controlsKey = ['admin', 'database-controls'] as const;
const controlButton =
  'lc-btn-secondary !min-h-10 aria-disabled:opacity-50 aria-disabled:cursor-not-allowed';

export function DatabaseControlsPanel() {
  const queryClient = useQueryClient();
  const lifetime = usePrincipalAbortScope();
  const controls = useQuery({
    queryKey: controlsKey,
    queryFn: ({ signal }) => listDatabaseControls(signal),
    gcTime: 0,
    retry: false,
    refetchOnMount: 'always',
  });
  const change = useMutation<
    DatabaseControl,
    unknown,
    { body: DatabaseControlChange; signal: AbortSignal }
  >({
    mutationFn: ({ body, signal }) => {
      signal.throwIfAborted();
      return changeDatabaseControl(body, signal);
    },
    retry: false,
    networkMode: 'always',
  });
  const [target, setTarget] = useState<DatabaseControl | null>(null);
  const [feedback, setFeedback] = useState<{ error: boolean; message: string } | null>(null);
  const [refreshingAfterChange, setRefreshingAfterChange] = useState(false);
  const changing = change.isPending || refreshingAfterChange;
  const blocked = changing || controls.isFetching;

  async function confirm() {
    const principalSignal = lifetime.current?.signal;
    if (!target || changing || !principalSignal || principalSignal.aborted) return;
    const body = {
      connection: target.connection,
      paused: !target.paused,
      revision: target.revision,
    };
    const controller = new AbortController();
    const abort = () => controller.abort();
    principalSignal.addEventListener('abort', abort, { once: true });
    const timeout = window.setTimeout(abort, 10_000);
    setFeedback(null);
    setRefreshingAfterChange(true);
    try {
      const saved = await change.mutateAsync({ body, signal: controller.signal });
      if (principalSignal.aborted) return;
      if (
        controller.signal.aborted ||
        saved.connection !== body.connection ||
        saved.paused !== body.paused
      ) {
        throw new Error('Invalid database control response.');
      }
      queryClient.setQueryData<DatabaseControls>(
        controlsKey,
        (current) =>
          current && {
            sources: current.sources.map((source) =>
              source.connection === saved.connection ? saved : source,
            ),
          },
      );
      setFeedback({
        error: false,
        message: `${saved.connection} queries ${saved.paused ? 'paused' : 'resumed'}.`,
      });
    } catch (error) {
      if (principalSignal.aborted) return;
      setFeedback({
        error: true,
        message:
          error instanceof ApiError && error.status === 409
            ? 'The control changed. Review its current state before trying again.'
            : 'The change could not be confirmed. Review the current state before trying again.',
      });
    } finally {
      window.clearTimeout(timeout);
      principalSignal.removeEventListener('abort', abort);
      if (!principalSignal.aborted) {
        setTarget(null);
        await queryClient.invalidateQueries({ queryKey: controlsKey, exact: true });
        if (!principalSignal.aborted) setRefreshingAfterChange(false);
      }
    }
  }

  const sources = controls.data?.sources ?? [];
  const accessError =
    controls.error instanceof ApiError && [401, 403].includes(controls.error.status);
  const readError =
    controls.error &&
    (accessError ? controls.error : new Error('Refresh the controls to try again.'));

  return (
    <section className="lc-surface-card overflow-hidden" aria-label="Database query availability">
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-5 py-4">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-sm font-semibold text-foreground">Database controls</h2>
            <PanelCapabilityBadge capability={ADMIN_PANEL_CAPABILITIES['database-controls']} />
          </div>
          <p className="mt-0.5 max-w-prose text-xs text-foreground-muted">
            Pause or resume queries for each database connection (confirmed, audited changes).
          </p>
        </div>
        <button
          type="button"
          className={controlButton}
          aria-disabled={blocked}
          onClick={() => {
            if (!blocked) void controls.refetch();
          }}
        >
          Refresh controls
        </button>
      </header>
      {feedback && (
        <p role={feedback.error ? 'alert' : 'status'} className="px-4 pt-3 text-sm">
          {feedback.message}
        </p>
      )}
      <PanelBody
        label="database controls"
        isLoading={controls.isPending}
        error={readError}
        isEmpty={!sources.length}
        emptyMessage="No database connections are enabled for this tenant."
        deadEndStatuses={[401, 403]}
        onRetry={() => void controls.refetch()}
      >
        <ul aria-label="Database connections" className="divide-y divide-border">
          {sources.map((source) => (
            <li
              key={source.connection}
              className="flex flex-wrap items-center justify-between gap-3 px-5 py-3.5"
            >
              <div className="min-w-0 space-y-1">
                <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1">
                  <strong className="break-all text-sm font-semibold">{source.connection}</strong>
                  <span className="lc-badge">{source.paused ? 'Paused' : 'Accepting queries'}</span>
                </div>
                <div className="flex flex-wrap gap-x-3 text-xs tabular-nums text-foreground-muted">
                  <span>{source.active} active</span>
                  <span>{source.waiting} waiting</span>
                </div>
              </div>
              <button
                type="button"
                className={controlButton}
                aria-disabled={blocked}
                aria-label={`${source.paused ? 'Resume' : 'Pause'} ${source.connection}`}
                onClick={() => {
                  if (!blocked) setTarget(source);
                }}
              >
                {source.paused ? 'Resume queries' : 'Pause queries'}
              </button>
            </li>
          ))}
        </ul>
      </PanelBody>
      {target && (
        <ConfirmDialog
          open
          title={`${target.paused ? 'Resume' : 'Pause'} ${target.connection}?`}
          description={
            target.paused
              ? 'New authorized queries can run after you resume this connection.'
              : 'New and queued queries will be declined. Active queries will be asked to stop.'
          }
          confirmLabel={target.paused ? 'Resume queries' : 'Pause queries'}
          busy={changing}
          busyLabel="Saving…"
          onConfirm={() => void confirm()}
          onCancel={() => setTarget(null)}
        />
      )}
    </section>
  );
}
