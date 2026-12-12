/**
 * RunDetail (#237, AC-2/AC-3) — the full record of one run: status, trigger,
 * inputs, the persisted transcript (tool calls + deltas), the grounded citations
 * (click a chip → the kit SourceInspector), output artifacts, and — for a
 * failed/escalated run — the typed error/escalation reason prominently, never a
 * blank pane (AC-3). A queued/running run offers Cancel (with confirm) and, once it
 * has sat far longer than a run normally takes, an honest "possibly stalled" cue
 * instead of reading as healthy (#376); an owner-cancelled run reads as cancelled.
 *
 * Reuses the design kit: RetrievalTrace (the transcript disclosure),
 * CitationChip + SourceInspector (the citations), StatusDot (status). The
 * assistant answer is rendered through the sanitizing MarkdownView pipeline
 * (frontend/AGENTS.md "rendered, never raw"). A non-terminal run polls (queries.ts
 * refetchInterval) so an in-progress run's status/transcript catch up.
 *
 * Two independently-scrollable panes: the run body (left) and the source inspector
 * (right), each in a min-h-0 flex cell so long transcripts never force whole-page
 * scroll.
 */
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import type { Citation, Run } from '@/api';
import { MarkdownView } from '@/lib/markdown';
import { validMediaTimeSpan } from '@/lib/mediaTime';
import { CitationChip, Icon, RetrievalTrace, SourceInspector, StatusDot } from '@/ui';
import { useRun } from '../model/queries';
import {
  RUN_STATUS_LABEL,
  RUN_STATUS_TONE,
  TRIGGER_LABEL,
  formatDateTime,
  formatDuration,
  isCancellable,
  isCancelled,
  isFailureOrEscalation,
  isTerminal,
  runStallCue,
} from '../model/presentation';
import { assembleAnswer, citationToPassage, toTranscript, traceSummary } from '../model/transcript';
import { EscalationActions } from './EscalationActions';
import { RunCancelControl } from './RunCancelControl';
import { ErrorState, SkeletonRows } from './StateViews';
import { DocumentPreviewBody } from '@/components/DocumentPreviewBody';

export function RunDetail({ runId }: { runId: string }) {
  const query = useRun(runId);

  if (query.isPending) {
    return (
      <div className="mx-auto max-w-3xl px-5 py-6">
        <SkeletonRows count={4} label="Loading run…" />
      </div>
    );
  }
  if (query.isError) {
    return (
      <div className="mx-auto max-w-3xl px-5 py-6">
        <ErrorState
          title="Couldn’t load run"
          error={query.error}
          onRetry={() => void query.refetch()}
          busy={query.isFetching}
        />
      </div>
    );
  }

  return <RunBody run={query.data} live={query.isFetching && !isTerminal(query.data.status)} />;
}

function RunBody({ run, live }: { run: Run; live: boolean }) {
  const [selected, setSelected] = useState<Citation | null>(null);

  const answer = useMemo(() => assembleAnswer(run.steps), [run.steps]);
  const transcript = useMemo(() => toTranscript(run.steps), [run.steps]);
  const citations = run.citations ?? [];
  const flagged = isFailureOrEscalation(run.status);
  const cancelled = isCancelled(run);
  const queueTimedOut = run.status === 'failed' && run.error?.code === 'queue_wait_timeout';
  const queueDeadline = run.status === 'queued' ? run.queue_timeout_at : undefined;
  // Re-derived on every render; a non-terminal run polls every few seconds
  // (useRun), so the age stays current without a timer of its own.
  const stall = queueDeadline ? null : runStallCue(run);
  const selectedMediaSpan = selected
    ? validMediaTimeSpan(selected.time_start_ms, selected.time_end_ms)
    : null;

  const outputsText = useMemo(() => {
    if (!run.outputs || Object.keys(run.outputs).length === 0) return null;
    try {
      return JSON.stringify(run.outputs, null, 2);
    } catch {
      return null;
    }
  }, [run.outputs]);

  const inputsText = useMemo(() => {
    if (!run.inputs || Object.keys(run.inputs).length === 0) return null;
    try {
      return JSON.stringify(run.inputs, null, 2);
    } catch {
      return null;
    }
  }, [run.inputs]);

  return (
    <div className="flex h-full min-h-0 flex-col overflow-auto lg:flex-row lg:overflow-hidden">
      {/* --- Run body (independently scrollable) --- */}
      <div className="min-h-0 min-w-0 flex-auto px-6 py-6 lg:flex-1 lg:overflow-y-auto">
        <div className="mx-auto max-w-3xl space-y-5">
          <header className="lc-surface-card space-y-3.5 p-5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <Link
                to="/runs"
                className="inline-flex items-center gap-1.5 text-xs font-medium text-foreground-muted transition-colors hover:text-foreground"
              >
                <Icon name="corner-down-left" className="shrink-0" />
                Back to run history
              </Link>
              {live ? (
                <span
                  className="inline-flex items-center gap-1.5 rounded-full border border-border bg-[var(--surface-2)] px-2.5 py-0.5 text-xs text-foreground-muted"
                  aria-live="polite"
                >
                  <StatusDot tone="sync" title="Live" />
                  Updating…
                </span>
              ) : null}
            </div>

            <div className="flex flex-wrap items-center gap-2.5">
              <StatusDot tone={RUN_STATUS_TONE[run.status]} label={RUN_STATUS_LABEL[run.status]} />
              <span className="rounded-full border border-border bg-[var(--surface-2)] px-2.5 py-0.5 text-xs font-medium text-foreground-muted">
                {TRIGGER_LABEL[run.trigger]}
              </span>
              <span className="lc-mono text-xs text-[var(--text-subtle)]">
                #{run.id.slice(0, 8)}
              </span>
            </div>

            <dl className="flex flex-wrap gap-x-5 gap-y-1.5 border-t border-border/70 pt-3 text-xs text-foreground-muted tabular-nums">
              <Meta label="Queued" value={formatDateTime(run.created_at)} />
              <Meta label="Started" value={formatDateTime(run.started_at)} />
              <Meta label="Finished" value={formatDateTime(run.finished_at)} />
              <Meta label="Duration" value={formatDuration(run.started_at, run.finished_at)} />
              {queueTimedOut ? (
                <Meta label="Queue wait" value={formatDuration(run.created_at, run.finished_at)} />
              ) : null}
            </dl>

            {queueDeadline ? <QueueWait createdAt={run.created_at} deadline={queueDeadline} /> : null}
            {/* A stuck run must not read as healthy (#376): an age-based cue. */}
            {stall ? (
              <p
                role="status"
                aria-label="Possibly stalled"
                className="flex items-start gap-2 rounded-lg border border-warn/50 bg-warn/10 p-3 text-sm text-warn"
              >
                <Icon name="clock" className="mt-0.5 shrink-0" />
                <span>{stall}</span>
              </p>
            ) : null}
            {isCancellable(run.status) ? <RunCancelControl run={run} /> : null}
          </header>

          {/* Failure / escalation surfaced first (AC-3) — never a blank pane. */}
          {flagged ? (
            <section
              role="alert"
              className={
                cancelled
                  ? 'lc-surface-card space-y-1.5 bg-[var(--surface-2)] p-5'
                  : run.status === 'failed'
                    ? 'space-y-1.5 rounded-xl border border-danger/50 bg-danger/10 p-5'
                    : 'space-y-1.5 rounded-xl border border-warn/50 bg-warn/10 p-5'
              }
            >
              <p
                className={`flex items-center gap-1.5 text-sm font-semibold ${cancelled ? 'text-foreground' : run.status === 'failed' ? 'text-danger' : 'text-warn'}`}
              >
                <Icon name={cancelled ? 'x' : 'alert-triangle'} className="shrink-0" />
                {cancelled
                  ? 'This run was cancelled'
                  : queueTimedOut
                    ? 'This run timed out in the queue'
                    : run.status === 'failed'
                      ? 'This run failed'
                      : 'This run was escalated — it needs a human'}
              </p>
              {run.error ? (
                <>
                  <p className="text-sm">{run.error.message}</p>
                  {queueTimedOut ? (
                    <Link to="/schedules" className="lc-btn-secondary mt-2">
                      Back to schedules
                    </Link>
                  ) : (
                    <p className="font-mono text-xs text-foreground-muted">code: {run.error.code}</p>
                  )}
                </>
              ) : (
                <p className="text-sm text-foreground-muted">
                  No reason was recorded for this run.
                </p>
              )}
              {/* The human handoff (E7-5, #239) — resume / cancel / reroute the escalated run. */}
              {run.status === 'escalated' ? <EscalationActions run={run} /> : null}
            </section>
          ) : null}

          {run.summary ? (
            <WorkspacePanel workspace="runs" panel="summary" label="Run summary">
              <section className="lc-surface-card space-y-1.5 p-5">
                <h2 className="text-sm font-semibold tracking-tight">Summary</h2>
                <p className="text-sm leading-relaxed text-foreground-muted">{run.summary}</p>
              </section>
            </WorkspacePanel>
          ) : null}

          {/* Transcript trace (tool calls / citations) via the kit RetrievalTrace. */}
          <WorkspacePanel workspace="runs" panel="transcript" label="Run transcript">
            <section className="lc-surface-card space-y-3 p-5">
              <h2 className="text-sm font-semibold tracking-tight">Transcript</h2>
              <RetrievalTrace
                summary={traceSummary(run.steps, run.citations)}
                defaultOpen={transcript.length > 0}
                steps={transcript.map((t) => ({
                  label: t.detail ? `${t.label} — ${firstLine(t.detail)}` : t.label,
                  excluded: t.kind === 'error',
                }))}
              />
            </section>
          </WorkspacePanel>

          {/* The assistant's answer — rendered, never raw. */}
          <WorkspacePanel workspace="runs" panel="output" label="Run output">
            <section className="lc-surface-card space-y-3 p-5">
              <h2 className="text-sm font-semibold tracking-tight">Output</h2>
              {answer ? (
                <MarkdownView className="text-sm">{answer}</MarkdownView>
              ) : run.status === 'queued' ? (
                <p className="text-sm text-foreground-muted">
                  Waiting for a worker to start this run — no output yet.
                </p>
              ) : run.status === 'running' ? (
                <p className="text-sm text-foreground-muted">The run is still producing output…</p>
              ) : (
                <p className="text-sm text-foreground-muted">This run produced no text output.</p>
              )}

              {citations.length > 0 ? (
                <div className="flex flex-wrap items-center gap-1.5 border-t border-border pt-3">
                  <span className="text-xs font-medium text-foreground-muted">Citations:</span>
                  {citations.map((c, i) => {
                    const span = validMediaTimeSpan(c.time_start_ms, c.time_end_ms);
                    return (
                      <CitationChip
                        key={c.id}
                        index={i + 1}
                        sourceTitle={c.document_name}
                        {...(span ? { timeStartMs: span.startMs } : {})}
                        active={selected?.id === c.id}
                        onClick={() => setSelected(c)}
                      />
                    );
                  })}
                </div>
              ) : null}
            </section>
          </WorkspacePanel>

          {/* Output artifacts (structured outputs). */}
          {outputsText ? (
            <WorkspacePanel workspace="runs" panel="artifacts" label="Output artifacts">
              <section className="lc-surface-card space-y-2.5 p-5">
                <h2 className="text-sm font-semibold tracking-tight">Output artifacts</h2>
                <pre className="lc-pre overflow-x-auto rounded-lg border border-border bg-[var(--surface-inset)] p-3.5 text-xs">
                  {outputsText}
                </pre>
              </section>
            </WorkspacePanel>
          ) : null}

          {/* Inputs snapshot. */}
          {inputsText ? (
            <WorkspacePanel workspace="runs" panel="inputs" label="Run inputs">
              <section className="lc-surface-card space-y-2.5 p-5">
                <h2 className="text-sm font-semibold tracking-tight">Inputs</h2>
                <pre className="lc-pre overflow-x-auto rounded-lg border border-border bg-[var(--surface-inset)] p-3.5 text-xs">
                  {inputsText}
                </pre>
              </section>
            </WorkspacePanel>
          ) : null}
        </div>
      </div>

      {/* --- Source inspector pane (independently scrollable) --- */}
      <WorkspacePanel
        as="aside"
        workspace="runs"
        panel="source"
        label="Run source"
        widthEdge="start"
        initialWidth={360}
        maxWideWidth={0.4}
        className="min-h-0 border-l border-border bg-surface"
      >
        <div className="p-5">
          {selected ? (
            <>
              <SourceInspector
                title={selected.document_name}
                passage={citationToPassage(selected)}
                onClose={() => setSelected(null)}
              />
              {selectedMediaSpan ? (
                <div className="mt-3 h-[28rem] overflow-hidden rounded-lg border border-border">
                  <DocumentPreviewBody
                    documentId={selected.document_id}
                    filename={selected.document_name}
                    initialTimeMs={selectedMediaSpan.startMs}
                  />
                </div>
              ) : null}
            </>
          ) : (
            <div className="flex flex-col items-center gap-2.5 rounded-lg border border-border bg-[var(--surface-2)] px-5 py-8 text-center">
              <span
                aria-hidden="true"
                className="grid h-10 w-10 place-items-center rounded-lg border border-border bg-surface text-foreground-muted"
              >
                <Icon name="file-text" />
              </span>
              <div className="space-y-1">
                <p className="text-sm font-semibold text-foreground">Citation inspector</p>
                <p className="text-xs leading-relaxed text-foreground-muted">
                  Select a citation to view its source.
                </p>
                <p className="text-xs text-[var(--text-subtle)] tabular-nums">
                  {citations.length > 0
                    ? `${citations.length} grounded citation${citations.length === 1 ? '' : 's'} available in this run.`
                    : 'No citations were attached to this run.'}
                </p>
              </div>
            </div>
          )}
        </div>
      </WorkspacePanel>
    </div>
  );
}

function QueueWait({ createdAt, deadline }: { createdAt: string; deadline: string }) {
  const [now, setNow] = useState(Date.now);

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1_000);
    return () => window.clearInterval(timer);
  }, []);

  const elapsed = formatDuration(createdAt, new Date(now).toISOString());
  return (
    <div className="space-y-2 text-sm text-foreground-muted">
      <p>
        Queued for <span className="tabular-nums font-medium text-foreground">{elapsed}</span>
      </p>
      {now >= Date.parse(deadline) ? (
        <p
          role="status"
          aria-label="Queue deadline passed"
          className="rounded-lg border border-warn/50 bg-warn/10 p-3 text-warn"
        >
          No worker picked up this run before its deadline. Cancel the run or wait for its status
          to update. Ask an administrator to check worker availability before trying again.
        </p>
      ) : null}
    </div>
  );
}

function Meta({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex items-baseline gap-1.5">
      <dt className="text-[var(--text-subtle)]">{label}</dt>
      <dd className="font-medium text-foreground">{value}</dd>
    </div>
  );
}

function firstLine(text: string): string {
  const line = text.split('\n')[0] ?? '';
  return line.length > 80 ? `${line.slice(0, 80)}…` : line;
}
