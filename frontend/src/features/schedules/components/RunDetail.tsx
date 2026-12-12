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
import { useMemo, useState } from 'react';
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
  // Re-derived on every render; a non-terminal run polls every few seconds
  // (useRun), so the age stays current without a timer of its own.
  const stall = runStallCue(run);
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
      <div className="min-h-0 min-w-0 flex-auto px-5 py-6 lg:flex-1 lg:overflow-y-auto">
        <div className="mx-auto max-w-2xl space-y-6">
          <header className="space-y-2">
            <Link
              to="/runs"
              className="inline-flex items-center gap-1 text-sm text-foreground-muted hover:text-foreground"
            >
              <Icon name="corner-down-left" className="shrink-0" />
              Back to run history
            </Link>
            <div className="flex flex-wrap items-center gap-2">
              <StatusDot tone={RUN_STATUS_TONE[run.status]} label={RUN_STATUS_LABEL[run.status]} />
              <span className="rounded-full bg-surface-muted px-2 py-0.5 text-xs text-foreground-muted">
                {TRIGGER_LABEL[run.trigger]}
              </span>
              {live ? (
                <span
                  className="inline-flex items-center gap-1 text-xs text-foreground-muted"
                  aria-live="polite"
                >
                  <StatusDot tone="sync" title="Live" />
                  Updating…
                </span>
              ) : null}
            </div>
            <dl className="flex flex-wrap gap-x-6 gap-y-1 text-xs text-foreground-muted">
              <Meta label="Queued" value={formatDateTime(run.created_at)} />
              <Meta label="Started" value={formatDateTime(run.started_at)} />
              <Meta label="Finished" value={formatDateTime(run.finished_at)} />
            </dl>
            {/* A stuck run must not read as healthy (#376): an age-based cue. */}
            {stall ? (
              <p
                role="status"
                aria-label="Possibly stalled"
                className="flex items-start gap-1.5 rounded-md border border-warn/50 bg-warn/10 p-3 text-sm text-warn"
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
                  ? 'space-y-1 rounded-lg border border-border bg-surface-muted p-4'
                  : run.status === 'failed'
                    ? 'space-y-1 rounded-lg border border-danger/50 bg-danger/10 p-4'
                    : 'space-y-1 rounded-lg border border-warn/50 bg-warn/10 p-4'
              }
            >
              <p
                className={`flex items-center gap-1.5 text-sm font-semibold ${cancelled ? 'text-foreground' : run.status === 'failed' ? 'text-danger' : 'text-warn'}`}
              >
                <Icon name={cancelled ? 'x' : 'alert-triangle'} className="shrink-0" />
                {cancelled
                  ? 'This run was cancelled'
                  : run.status === 'failed'
                    ? 'This run failed'
                    : 'This run was escalated — it needs a human'}
              </p>
              {run.error ? (
                <>
                  <p className="text-sm">{run.error.message}</p>
                  <p className="font-mono text-xs text-foreground-muted">code: {run.error.code}</p>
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
              <section className="space-y-1">
                <h2 className="text-sm font-medium">Summary</h2>
                <p className="text-sm text-foreground-muted">{run.summary}</p>
              </section>
            </WorkspacePanel>
          ) : null}

          {/* Transcript trace (tool calls / citations) via the kit RetrievalTrace. */}
          <WorkspacePanel workspace="runs" panel="transcript" label="Run transcript">
            <section className="space-y-2">
              <h2 className="text-sm font-medium">Transcript</h2>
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
            <section className="space-y-2">
              <h2 className="text-sm font-medium">Output</h2>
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
                <div className="flex flex-wrap items-center gap-1.5 pt-1">
                  <span className="text-xs text-foreground-muted">Citations:</span>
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
              <section className="space-y-2">
                <h2 className="text-sm font-medium">Output artifacts</h2>
                <pre className="lc-pre overflow-x-auto rounded-md border border-border bg-surface-muted p-3 text-xs">
                  {outputsText}
                </pre>
              </section>
            </WorkspacePanel>
          ) : null}

          {/* Inputs snapshot. */}
          {inputsText ? (
            <WorkspacePanel workspace="runs" panel="inputs" label="Run inputs">
              <section className="space-y-2">
                <h2 className="text-sm font-medium">Inputs</h2>
                <pre className="lc-pre overflow-x-auto rounded-md border border-border bg-surface-muted p-3 text-xs">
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
        <div className="p-4">
          {selected ? (
            <>
              <SourceInspector
                title={selected.document_name}
                passage={citationToPassage(selected)}
                onClose={() => setSelected(null)}
              />
              {selectedMediaSpan ? (
                <div className="mt-3 h-[28rem] overflow-hidden rounded-md border border-border">
                  <DocumentPreviewBody
                    documentId={selected.document_id}
                    filename={selected.document_name}
                    initialTimeMs={selectedMediaSpan.startMs}
                  />
                </div>
              ) : null}
            </>
          ) : (
            <div className="lc-state">
              <Icon name="file-text" />
              <span>Select a citation to view its source.</span>
            </div>
          )}
        </div>
      </WorkspacePanel>
    </div>
  );
}

function Meta({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex gap-1">
      <dt className="font-medium">{label}:</dt>
      <dd>{value}</dd>
    </div>
  );
}

function firstLine(text: string): string {
  const line = text.split('\n')[0] ?? '';
  return line.length > 80 ? `${line.slice(0, 80)}…` : line;
}
