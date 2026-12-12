/**
 * Shared async-state views for the schedules + runs slice (#237) — loading
 * skeletons, an actionable error (retry, with honest 401/404 messaging), and an
 * empty placeholder. Every async surface in the slice reuses these so no pane is
 * ever blank (frontend/AGENTS.md "every state, not just success").
 */
import type { ReactNode } from 'react';
import { ApiError } from '@/api';
import { Icon, type IconName } from '@/ui';

/** N hairline-divided skeleton rows for a loading operational list. */
export function SkeletonRows({ count = 5, label }: { count?: number; label: string }) {
  return (
    <div
      role="status"
      aria-live="polite"
      aria-busy="true"
      className="lc-surface-card divide-y divide-border overflow-hidden"
    >
      <span className="sr-only">{label}</span>
      {Array.from({ length: count }, (_, i) => (
        <div
          key={i}
          className="flex items-center justify-between gap-4 px-4 py-3.5"
          aria-hidden="true"
        >
          <div className="min-w-0 flex-1 space-y-2">
            <div className="lc-skeleton" style={{ width: '32%' }} />
            <div className="lc-skeleton" style={{ width: '54%' }} />
          </div>
          <div className="lc-skeleton" style={{ width: 92, height: 28 }} />
        </div>
      ))}
    </div>
  );
}

/**
 * Focused Operate empty state — clear what-will-appear guidance and primary
 * action, zero decorative brochure grids.
 */
export function EmptyState({
  title,
  message,
  icon = 'sparkles',
  action,
}: {
  title: string;
  message: string;
  icon?: IconName;
  action?: ReactNode;
}) {
  return (
    <div className="mx-auto max-w-2xl py-4">
      <div className="lc-empty-state">
        <span className="lc-empty-state__icon" aria-hidden="true">
          <Icon name={icon} />
        </span>
        <div>
          <h2 className="lc-empty-state__title">{title}</h2>
          <p className="lc-empty-state__body">{message}</p>
        </div>
        {action ? <div className="lc-empty-state__actions">{action}</div> : null}
      </div>
    </div>
  );
}

/**
 * An actionable error. A 401 (INV-4) is a re-auth dead-end and a 404 (INV-1/2) is
 * existence non-disclosure — both are messaged honestly and NOT offered a
 * pointless retry; everything else gets a retry button.
 */
export function ErrorState({
  error,
  onRetry,
  busy,
  title,
}: {
  error: unknown;
  onRetry: () => void;
  busy: boolean;
  title: string;
}) {
  const status = error instanceof ApiError ? error.status : 0;
  const deadEnd = status === 401 || status === 404;
  const message =
    status === 401
      ? 'Your session expired. Sign in again to continue.'
      : status === 404
        ? 'This no longer exists, or you don’t have access to it.'
        : error instanceof ApiError
          ? error.displayMessage || 'Something went wrong.'
          : 'Something went wrong.';

  return (
    <div
      role="alert"
      className="mx-auto flex max-w-2xl flex-col items-center gap-3 rounded-xl border border-danger/40 bg-danger/10 p-8 text-center text-sm"
    >
      <Icon name="alert-triangle" aria-hidden="true" className="text-danger" />
      <p className="font-semibold text-danger">{title}</p>
      <p className="max-w-sm text-foreground-muted">{message}</p>
      {!deadEnd ? (
        <button type="button" onClick={onRetry} disabled={busy} className="lc-btn-secondary">
          {busy ? 'Retrying…' : 'Retry'}
        </button>
      ) : null}
    </div>
  );
}

/** Shared cursor pagination control (prev/next over an opaque cursor stack). */
export function Pagination({
  canPrev,
  canNext,
  onPrev,
  onNext,
  page,
  label,
}: {
  canPrev: boolean;
  canNext: boolean;
  onPrev: () => void;
  onNext: () => void;
  page: number;
  label: string;
}) {
  return (
    <nav
      aria-label={label}
      className="flex shrink-0 items-center justify-between border-t border-border bg-surface px-6 py-2.5 text-sm"
    >
      <span className="text-xs font-medium text-foreground-muted tabular-nums">Page {page}</span>
      <div className="flex items-center gap-2">
        <button
          type="button"
          onClick={onPrev}
          disabled={!canPrev}
          className="lc-btn-secondary min-h-[32px] px-3 text-xs"
        >
          Previous
        </button>
        <button
          type="button"
          onClick={onNext}
          disabled={!canNext}
          className="lc-btn-secondary min-h-[32px] px-3 text-xs"
        >
          Next
        </button>
      </div>
    </nav>
  );
}
