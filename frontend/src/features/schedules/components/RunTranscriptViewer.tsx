/**
 * RunTranscriptViewer (#599) — accessible, Craft-First structured transcript and
 * tool I/O inspector for RunDetail.
 *
 * Replaces the single-line `RetrievalTrace` truncation (`Called search — {`)
 * with semantic `<button aria-expanded>` disclosures for every tool step,
 * formatted scrollable/wrappable monospace JSON, safe-only clipboard copy,
 * explicit server-authored redaction and truncation indicators (`retained_bytes`
 * of `original_bytes`), distinct missing / empty / redacted / truncated / failed
 * / denied states, and typed navigation to artifacts (`/artifacts?artifact=...`)
 * and inline lazy-loaded `CodeRunDetail` inspection.
 *
 * Security: renders ONLY server-redacted, bounded payloads; never runs frontend
 * secret regexes and never fetches `CodeRunDetail` until explicitly expanded.
 */
import { useId, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import type { Citation, RunStep, ToolStepReference } from '@/api';
import { CodeRunDetail } from '@/features/codeRuns';
import { cn } from '@/lib/cn';
import { Icon } from '@/ui';
import { formatDateTime } from '../model/presentation';
import {
  formatByteCount,
  toTranscriptEntries,
  traceSummary,
  type CitationTranscriptEntry,
  type ErrorTranscriptEntry,
  type ToolPayloadView,
  type ToolTranscriptEntry,
} from '../model/transcript';

export interface RunTranscriptViewerProps {
  steps: RunStep[] | undefined;
  citations: Citation[] | undefined;
  defaultOpen?: boolean;
}

function copySafeText(text: string): Promise<boolean> {
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    return navigator.clipboard.writeText(text).then(
      () => true,
      () => false,
    );
  }
  return Promise.resolve(false);
}

export function RunTranscriptViewer({
  steps,
  citations,
  defaultOpen,
}: RunTranscriptViewerProps) {
  const entries = useMemo(() => toTranscriptEntries(steps), [steps]);
  const summary = useMemo(() => traceSummary(steps, citations), [steps, citations]);
  const [open, setOpen] = useState(defaultOpen ?? entries.length > 0);
  const regionId = useId();

  return (
    <div className="rounded-lg border border-border bg-surface">
      <button
        type="button"
        aria-expanded={open}
        aria-controls={regionId}
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center justify-between gap-2 px-3.5 py-2.5 text-left text-xs font-medium text-foreground transition-colors hover:bg-[var(--surface-2)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
      >
        <span className="flex min-w-0 items-center gap-2">
          <Icon name="list" className="shrink-0 text-foreground-muted" aria-hidden="true" />
          <span>Execution steps</span>
          <span className="truncate font-normal text-foreground-muted tabular-nums">
            {summary}
          </span>
        </span>
        <Icon
          name="chevron-down"
          aria-hidden="true"
          className={cn(
            'shrink-0 text-foreground-muted transition-transform duration-150',
            open && 'rotate-180',
          )}
        />
      </button>

      {open ? (
        <div
          id={regionId}
          role="region"
          aria-label="Transcript steps"
          className="border-t border-border"
        >
          {entries.length === 0 ? (
            <p className="px-3.5 py-3 text-xs text-foreground-muted">
              No tool calls or trace steps recorded.
            </p>
          ) : (
            <ol className="divide-y divide-border" aria-label="Transcript steps list">
              {entries.map((entry) => {
                if (entry.kind === 'tool') {
                  return <ToolStepRow key={entry.id} entry={entry} />;
                }
                if (entry.kind === 'citation') {
                  return <CitationStepRow key={entry.id} entry={entry} />;
                }
                return <ErrorStepRow key={entry.id} entry={entry} />;
              })}
            </ol>
          )}
        </div>
      ) : null}
    </div>
  );
}

const STATUS_LABEL: Record<ToolTranscriptEntry['status'], string> = {
  called: 'called',
  ok: 'ok',
  failed: 'failed',
  denied: 'denied',
};

const STATUS_PILL_CLASS: Record<ToolTranscriptEntry['status'], string> = {
  called: 'border-border bg-[var(--surface-2)] text-foreground-muted',
  ok: 'border-border bg-[var(--surface-2)] text-foreground',
  failed: 'border-danger/40 bg-danger/10 text-danger',
  denied: 'border-warn/50 bg-warn/10 text-warn',
};

function ToolStepRow({ entry }: { entry: ToolTranscriptEntry }) {
  const [expanded, setExpanded] = useState(false);
  const [openCodeRunId, setOpenCodeRunId] = useState<string | null>(null);
  const panelId = useId();

  const anyRedacted = entry.arguments.redacted || entry.result?.redacted === true;
  const anyTruncated = entry.arguments.truncated || entry.result?.truncated === true;
  const statusIcon =
    entry.status === 'ok'
      ? 'check'
      : entry.status === 'failed'
        ? 'x'
        : entry.status === 'denied'
          ? 'shield-x'
          : 'clock';

  return (
    <li className="min-w-0">
      <button
        type="button"
        aria-expanded={expanded}
        aria-controls={panelId}
        onClick={() => setExpanded((v) => !v)}
        className="flex w-full flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 text-left text-xs transition-colors hover:bg-[var(--surface-2)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent"
      >
        <span className="flex min-w-0 flex-1 items-center gap-2">
          <Icon
            name={statusIcon}
            aria-hidden="true"
            className={cn(
              'shrink-0',
              entry.status === 'failed'
                ? 'text-danger'
                : entry.status === 'denied'
                  ? 'text-warn'
                  : 'text-foreground-muted',
            )}
          />
          <span translate="no" className="shrink-0 font-mono font-medium text-foreground">
            {entry.tool}
          </span>
          {entry.summary ? (
            <span className="min-w-0 truncate text-foreground-muted">{entry.summary}</span>
          ) : null}
        </span>

        <span className="flex shrink-0 flex-wrap items-center gap-1.5 tabular-nums">
          <span
            className={cn(
              'rounded border px-1.5 py-0.5 font-mono text-[11px]',
              STATUS_PILL_CLASS[entry.status],
            )}
          >
            {STATUS_LABEL[entry.status]}
          </span>
          {entry.durationMs !== undefined ? (
            <span className="rounded border border-border bg-surface px-1.5 py-0.5 font-mono text-[11px] text-foreground-muted">
              {entry.durationMs} ms
            </span>
          ) : null}
          {entry.riskTier ? (
            <span className="rounded border border-border bg-surface px-1.5 py-0.5 font-mono text-[11px] text-foreground-muted">
              {entry.riskTier}
            </span>
          ) : null}
          {anyRedacted ? (
            <span className="rounded border border-warn/40 bg-warn/10 px-1.5 py-0.5 text-[11px] text-warn">
              Redacted
            </span>
          ) : null}
          {anyTruncated ? (
            <span className="rounded border border-border bg-[var(--surface-2)] px-1.5 py-0.5 text-[11px] text-foreground-muted">
              Truncated
            </span>
          ) : null}
          <Icon
            name="chevron-down"
            aria-hidden="true"
            className={cn(
              'text-foreground-muted transition-transform duration-150',
              expanded && 'rotate-180',
            )}
          />
        </span>
      </button>

      {expanded ? (
        <div
          id={panelId}
          role="region"
          aria-label={`Details for ${entry.tool}`}
          className="space-y-3 border-t border-border bg-[var(--surface-2)] px-3.5 py-3"
        >
          {/* Correlation, timing, governance metadata */}
          <dl className="flex flex-wrap gap-x-4 gap-y-1.5 text-[11px] text-foreground-muted tabular-nums">
            <MetaItem label="Seq" value={entry.resultSeq !== undefined ? `#${entry.seq} → #${entry.resultSeq}` : `#${entry.seq}`} mono />
            {entry.callId ? <MetaItem label="Call ID" value={entry.callId} mono /> : null}
            {entry.durationMs !== undefined ? (
              <MetaItem label="Duration" value={`${entry.durationMs} ms`} mono />
            ) : null}
            {entry.hitCount !== undefined ? (
              <MetaItem label="Hits" value={String(entry.hitCount)} mono />
            ) : null}
            {entry.riskTier ? (
              <MetaItem
                label="Risk"
                value={
                  entry.requiresApproval ? `${entry.riskTier} · approval required` : entry.riskTier
                }
                mono
              />
            ) : null}
            {entry.calledAt ? (
              <MetaItem label="Started" value={formatDateTime(entry.calledAt)} />
            ) : null}
            {entry.finishedAt ? (
              <MetaItem label="Finished" value={formatDateTime(entry.finishedAt)} />
            ) : null}
          </dl>

          {/* Error / denial callout */}
          {entry.status === 'failed' || entry.status === 'denied' ? (
            <div
              role="status"
              className={cn(
                'space-y-1 rounded border p-2.5 text-xs',
                entry.status === 'denied'
                  ? 'border-warn/40 bg-warn/10 text-warn'
                  : 'border-danger/40 bg-danger/10 text-danger',
              )}
            >
              <p className="font-medium">
                {entry.status === 'denied' ? 'Tool call denied' : 'Tool call failed'}
                {entry.error ? (
                  <span className="ml-1.5 font-mono font-normal">({entry.error})</span>
                ) : null}
              </p>
              {entry.deniedReason ? (
                <p className="font-mono text-[11px]">reason: {entry.deniedReason}</p>
              ) : null}
              {entry.summary && entry.summary !== entry.error ? (
                <p className="text-foreground">{entry.summary}</p>
              ) : null}
            </div>
          ) : null}

          {/* Typed result references (artifacts & code runs) */}
          {entry.references.length > 0 ? (
            <ReferenceBar
              references={entry.references}
              openCodeRunId={openCodeRunId}
              onToggleCodeRun={(id) => setOpenCodeRunId((curr) => (curr === id ? null : id))}
            />
          ) : null}

          {/* Structured arguments */}
          <PayloadSection
            title="Arguments"
            copyLabel="Copy inputs"
            emptyMessage="Empty object ({}) — tool called with no arguments."
            missingMessage="No arguments recorded for this step."
            payload={entry.arguments}
          />

          {/* Structured result */}
          {entry.result ? (
            <PayloadSection
              title="Result"
              copyLabel="Copy result"
              emptyMessage="Empty result payload ({})."
              missingMessage="No structured result payload recorded."
              payload={entry.result}
            />
          ) : (
            <div className="space-y-1">
              <h3 className="text-[11px] font-medium text-foreground-muted">Result</h3>
              <p className="text-xs text-foreground-muted">
                No result recorded for this tool call.
              </p>
            </div>
          )}
        </div>
      ) : null}
    </li>
  );
}

function ReferenceBar({
  references,
  openCodeRunId,
  onToggleCodeRun,
}: {
  references: ToolStepReference[];
  openCodeRunId: string | null;
  onToggleCodeRun: (id: string) => void;
}) {
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        {references.map((ref) => {
          if (ref.kind === 'artifact') {
            return (
              <Link
                key={`artifact:${ref.id}`}
                to={`/artifacts?artifact=${encodeURIComponent(ref.id)}`}
                className="inline-flex items-center gap-1.5 rounded border border-border bg-surface px-2.5 py-1 text-xs font-medium text-foreground transition-colors hover:bg-[var(--surface-inset)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
              >
                <Icon name="file-text" aria-hidden="true" className="shrink-0 text-foreground-muted" />
                <span>{ref.label || 'Artifact'}</span>
                <span className="font-mono text-[11px] text-foreground-muted">
                  {ref.id.slice(0, 8)}
                </span>
                <Icon name="arrow-up-right" aria-hidden="true" className="shrink-0 text-foreground-muted" />
              </Link>
            );
          }
          const isOpen = openCodeRunId === ref.id;
          return (
            <button
              key={`code_run:${ref.id}`}
              type="button"
              aria-expanded={isOpen}
              onClick={() => onToggleCodeRun(ref.id)}
              className="inline-flex items-center gap-1.5 rounded border border-border bg-surface px-2.5 py-1 text-xs font-medium text-foreground transition-colors hover:bg-[var(--surface-inset)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
            >
              <Icon name="play" aria-hidden="true" className="shrink-0 text-foreground-muted" />
              <span>{isOpen ? 'Hide code run' : `Inspect ${ref.label || 'code run'}`}</span>
              <span className="font-mono text-[11px] text-foreground-muted">
                {ref.id.slice(0, 8)}
              </span>
            </button>
          );
        })}
      </div>

      {openCodeRunId ? (
        <div className="rounded-lg border border-border bg-surface">
          <CodeRunDetail
            runId={openCodeRunId}
            resolveArtifactHref={(id) => `/artifacts?artifact=${encodeURIComponent(id)}`}
          />
        </div>
      ) : null}
    </div>
  );
}

function PayloadSection({
  title,
  copyLabel,
  emptyMessage,
  missingMessage,
  payload,
}: {
  title: string;
  copyLabel: string;
  emptyMessage: string;
  missingMessage: string;
  payload: ToolPayloadView;
}) {
  const [wrap, setWrap] = useState(true);
  const [copied, setCopied] = useState(false);

  const hasJson =
    payload.state !== 'missing' &&
    payload.state !== 'empty' &&
    payload.formattedJson !== undefined;

  const handleCopy = async () => {
    if (!payload.formattedJson) return;
    const ok = await copySafeText(payload.formattedJson);
    if (ok) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    }
  };

  return (
    <div className="min-w-0 space-y-1.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5">
          <h3 className="text-[11px] font-medium text-foreground">{title}</h3>
          {payload.state === 'empty' ? (
            <span className="rounded border border-border bg-surface px-1.5 py-0.5 font-mono text-[10px] text-foreground-muted">
              empty
            </span>
          ) : null}
          {payload.state === 'missing' ? (
            <span className="rounded border border-border bg-surface px-1.5 py-0.5 font-mono text-[10px] text-foreground-muted">
              missing
            </span>
          ) : null}
          {payload.redacted ? (
            <span className="rounded border border-warn/40 bg-warn/10 px-1.5 py-0.5 text-[10px] text-warn">
              Redacted server-side
            </span>
          ) : null}
          {payload.truncated ? (
            <span className="rounded border border-border bg-surface px-1.5 py-0.5 text-[10px] text-foreground-muted tabular-nums">
              Truncated
            </span>
          ) : null}
        </div>

        {hasJson ? (
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              aria-pressed={wrap}
              onClick={() => setWrap((v) => !v)}
              className="rounded border border-border bg-surface px-2 py-0.5 text-[11px] text-foreground-muted transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
            >
              {wrap ? 'Wrap: on' : 'Wrap: off'}
            </button>
            <button
              type="button"
              aria-label={copyLabel}
              onClick={() => void handleCopy()}
              className="rounded border border-border bg-surface px-2 py-0.5 text-[11px] text-foreground-muted transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
            >
              {copied ? 'Copied' : 'Copy JSON'}
            </button>
            <span className="sr-only" aria-live="polite">
              {copied ? `${title} JSON copied to clipboard` : ''}
            </span>
          </div>
        ) : null}
      </div>

      {payload.redacted ? (
        <p className="text-[11px] text-warn">
          Sensitive fields redacted server-side
          {payload.redactedFields.length > 0 ? (
            <>
              :{' '}
              <span className="font-mono">{payload.redactedFields.join(', ')}</span>
            </>
          ) : (
            '.'
          )}
        </p>
      ) : null}

      {payload.truncated ? (
        <p className="text-[11px] text-foreground-muted tabular-nums">
          {payload.retainedBytes !== undefined && payload.originalBytes !== undefined
            ? `Truncated to ${formatByteCount(payload.retainedBytes)} of ${formatByteCount(payload.originalBytes)} bytes.`
            : 'Payload truncated to stay within display bounds.'}
        </p>
      ) : null}

      {payload.state === 'missing' ? (
        <p className="text-xs text-foreground-muted">{missingMessage}</p>
      ) : payload.state === 'empty' ? (
        <p className="text-xs text-foreground-muted">{emptyMessage}</p>
      ) : (
        <pre
          className={cn(
            'max-h-72 overflow-auto rounded border border-border bg-[var(--surface-inset)] p-3 font-mono text-xs text-foreground',
            wrap ? 'whitespace-pre-wrap break-words' : 'whitespace-pre',
          )}
        >
          {payload.formattedJson}
        </pre>
      )}
    </div>
  );
}

function CitationStepRow({ entry }: { entry: CitationTranscriptEntry }) {
  return (
    <li className="flex items-start gap-2 px-3.5 py-2.5 text-xs">
      <Icon
        name={entry.redacted ? 'lock' : 'file-text'}
        aria-hidden="true"
        className="mt-0.5 shrink-0 text-foreground-muted"
      />
      <div className="min-w-0 flex-1 space-y-0.5">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-medium text-foreground">Passage cited</span>
          {entry.documentName ? (
            <span className="truncate text-foreground-muted">{entry.documentName}</span>
          ) : null}
          {entry.redacted ? (
            <span className="rounded border border-warn/40 bg-warn/10 px-1.5 py-0.5 text-[11px] text-warn">
              Withheld
            </span>
          ) : null}
        </div>
        {entry.redacted ? (
          <p className="text-foreground-muted">
            Passage withheld because source access was revoked.
          </p>
        ) : entry.snippet ? (
          <p className="line-clamp-2 text-foreground-muted">{entry.snippet}</p>
        ) : null}
      </div>
    </li>
  );
}

function ErrorStepRow({ entry }: { entry: ErrorTranscriptEntry }) {
  const [expanded, setExpanded] = useState(false);
  const [copied, setCopied] = useState(false);
  const panelId = useId();

  const handleCopy = async () => {
    if (!entry.formattedJson) return;
    const ok = await copySafeText(entry.formattedJson);
    if (ok) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    }
  };

  return (
    <li className="min-w-0">
      <button
        type="button"
        aria-expanded={expanded}
        aria-controls={panelId}
        onClick={() => setExpanded((v) => !v)}
        className="flex w-full items-center justify-between gap-2 px-3.5 py-2.5 text-left text-xs text-danger transition-colors hover:bg-danger/5 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent"
      >
        <span className="flex min-w-0 items-center gap-2">
          <Icon name="alert-triangle" aria-hidden="true" className="shrink-0" />
          <span className="font-medium">Error</span>
          {entry.code ? <span className="font-mono">{entry.code}</span> : null}
          {entry.message ? (
            <span className="truncate text-foreground-muted">{entry.message}</span>
          ) : null}
        </span>
        <Icon
          name="chevron-down"
          aria-hidden="true"
          className={cn(
            'shrink-0 text-foreground-muted transition-transform duration-150',
            expanded && 'rotate-180',
          )}
        />
      </button>

      {expanded ? (
        <div
          id={panelId}
          role="region"
          aria-label="Error step detail"
          className="space-y-2 border-t border-border bg-[var(--surface-2)] px-3.5 py-3"
        >
          {entry.formattedJson ? (
            <>
              <div className="flex justify-end">
                <button
                  type="button"
                  aria-label="Copy error detail"
                  onClick={() => void handleCopy()}
                  className="rounded border border-border bg-surface px-2 py-0.5 text-[11px] text-foreground-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                >
                  {copied ? 'Copied' : 'Copy JSON'}
                </button>
              </div>
              <pre className="max-h-60 overflow-auto whitespace-pre-wrap break-words rounded border border-border bg-[var(--surface-inset)] p-3 font-mono text-xs text-foreground">
                {entry.formattedJson}
              </pre>
            </>
          ) : (
            <p className="text-xs text-foreground-muted">No structured error detail recorded.</p>
          )}
        </div>
      ) : null}
    </li>
  );
}

function MetaItem({
  label,
  value,
  mono = false,
}: {
  label: string;
  value: string;
  mono?: boolean;
}) {
  return (
    <div className="flex items-baseline gap-1">
      <dt className="text-[var(--text-subtle)]">{label}:</dt>
      <dd className={cn('text-foreground', mono && 'font-mono')}>{value}</dd>
    </div>
  );
}
