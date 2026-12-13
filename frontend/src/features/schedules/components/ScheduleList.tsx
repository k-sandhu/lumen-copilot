/**
 * ScheduleList (#237, AC-1) — the `/schedules` list body. Shows each schedule
 * (assistant, cadence, timezone, next/last run, status) with an enabled toggle
 * and pause/resume + run-now buttons wired to the contract's POST endpoints, plus
 * an assistant + enabled filter and cursor pagination.
 *
 * Every async state is handled: loading (skeleton rows), empty (filtered vs.
 * genuinely empty), error (actionable retry with honest 401/404 messaging). A
 * run-now success surfaces a brief toast pointing at the run inbox so the user
 * knows where the manual run landed (AC-1/AC-2 bridge). Runs the list inside a
 * min-h-0 flex column so long lists scroll independently (frontend/AGENTS.md).
 */
import { useMemo, useState } from 'react';
import { Link, useLocation } from 'react-router-dom';
import { ApiError } from '@/api';
import type { Assistant, Schedule } from '@/api';
import { ScrollArea } from '@/components/ScrollArea';
import { Icon } from '@/ui';
import {
  useAssistantsList,
  usePauseSchedule,
  useResumeSchedule,
  useRunScheduleNow,
  useSchedules,
} from '../model/queries';
import { ScheduleRow } from './ScheduleRow';
import { EmptyState, ErrorState, Pagination, SkeletonRows } from './StateViews';

type EnabledFilter = 'all' | 'enabled' | 'paused';

export function ScheduleList() {
  const location = useLocation();
  const routeNotice =
    typeof (location.state as { notice?: unknown } | null)?.notice === 'string'
      ? (location.state as { notice: string }).notice
      : null;
  const [assistantId, setAssistantId] = useState('');
  const [enabledFilter, setEnabledFilter] = useState<EnabledFilter>('all');
  const [cursorStack, setCursorStack] = useState<(string | undefined)[]>([undefined]);
  const [toast, setToast] = useState<{ message: string; runId?: string } | null>(
    routeNotice ? { message: routeNotice } : null,
  );

  const cursor = cursorStack[cursorStack.length - 1];
  const query = useMemo(
    () => ({
      assistant_id: assistantId || undefined,
      enabled: enabledFilter === 'all' ? undefined : enabledFilter === 'enabled',
      cursor,
    }),
    [assistantId, enabledFilter, cursor],
  );

  const schedules = useSchedules(query);
  const assistants = useAssistantsList();

  const pause = usePauseSchedule();
  const resume = useResumeSchedule();
  const runNow = useRunScheduleNow();

  const assistantName = useMemo(() => nameLookup(assistants.data?.items), [assistants.data]);

  const resetPaging = () => setCursorStack([undefined]);
  const nextPage = () => {
    const next = schedules.data?.next_cursor;
    if (next) setCursorStack((s) => [...s, next]);
  };
  const prevPage = () => setCursorStack((s) => (s.length > 1 ? s.slice(0, -1) : s));

  const onToggleEnabled = (schedule: Schedule) => {
    const mutation = schedule.enabled ? pause : resume;
    mutation.mutate(schedule.id);
  };
  const onRunNow = (schedule: Schedule) => {
    runNow.mutate(schedule.id, {
      onSuccess: ({ run_id }) =>
        setToast({
          message: `Queued a run of ${assistantName(schedule.assistant_id)}.`,
          runId: run_id,
        }),
      onError: (error) =>
        setToast({
          message:
            error instanceof ApiError && error.status === 409
              ? 'Couldn’t start — the assistant is unavailable or a run is already active.'
              : 'Couldn’t start the run. Please try again.',
        }),
    });
  };

  const hasFilters = assistantId !== '' || enabledFilter !== 'all';
  const items = schedules.data?.items ?? [];
  const activeCount = items.filter((s) => s.enabled).length;
  const pausedCount = items.length - activeCount;
  const showPagination = items.length > 0 || cursorStack.length > 1;

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="lc-page-header">
        <div className="lc-page-header__inner">
          <div className="min-w-0">
            <h1 className="lc-page-header__title">Schedules</h1>
            <p className="lc-page-header__sub">
              Recurring assistant runs — configure cadence, pause/resume, or run one on demand.
            </p>
          </div>
          <div className="lc-page-header__actions">
            <Link to="/runs" className="lc-btn-secondary">
              <Icon name="inbox" className="shrink-0" aria-hidden="true" />
              Run history
            </Link>
            <Link to="/schedules/new" className="lc-btn-primary">
              <Icon name="plus" className="shrink-0" aria-hidden="true" />
              New schedule
            </Link>
          </div>
        </div>
      </header>

      <div className="min-h-0 flex-1">
        <ScrollArea viewportClassName="px-6 py-5">
          <div className="mx-auto max-w-6xl space-y-4">
            {toast ? (
              <p
                role="status"
                className="flex items-center justify-between gap-2 rounded-lg border border-[var(--accent-line)] bg-[var(--accent-weak)] px-4 py-2.5 text-sm text-foreground"
              >
                <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
                  <span>{toast.message}</span>
                  {toast.runId ? (
                    <Link className="font-semibold underline" to={`/runs/${toast.runId}`}>
                      View run
                    </Link>
                  ) : null}
                </span>
                <button
                  type="button"
                  onClick={() => setToast(null)}
                  aria-label="Dismiss"
                  className="lc-iconbtn"
                >
                  <Icon name="x" aria-hidden="true" />
                </button>
              </p>
            ) : null}

            {schedules.isSuccess && (items.length > 0 || hasFilters) ? (
              <div className="flex flex-col gap-3">
                {items.length > 0 ? (
                  <dl
                    aria-label="Schedule counts"
                    className="flex flex-wrap items-center gap-x-5 gap-y-1.5 border-b border-border pb-3 text-xs text-foreground-muted tabular-nums"
                  >
                    <div className="flex items-baseline gap-1.5">
                      <dt>On page</dt>
                      <dd className="font-semibold text-foreground">{items.length}</dd>
                    </div>
                    <div className="flex items-baseline gap-1.5">
                      <dt>Active</dt>
                      <dd className="font-semibold text-foreground">{activeCount}</dd>
                    </div>
                    <div className="flex items-baseline gap-1.5">
                      <dt>Paused</dt>
                      <dd className="font-semibold text-foreground">{pausedCount}</dd>
                    </div>
                  </dl>
                ) : null}

                <form
                  aria-label="Schedule filters"
                  className="flex flex-wrap items-end gap-3"
                  onSubmit={(e) => e.preventDefault()}
                >
                  <label
                    htmlFor="sched-assistant"
                    className="flex flex-col gap-1 text-xs font-medium text-foreground-muted"
                  >
                    <span>Assistant</span>
                    <select
                      id="sched-assistant"
                      value={assistantId}
                      onChange={(e) => {
                        setAssistantId(e.target.value);
                        resetPaging();
                      }}
                      className="w-56 rounded-lg border border-border bg-surface px-3 py-1.5 text-sm text-foreground outline-none transition-[border-color] duration-150 focus-visible:border-accent focus-visible:ring-2 focus-visible:ring-accent"
                    >
                      <option value="">All assistants</option>
                      {assistants.data?.items.map((a) => (
                        <option key={a.id} value={a.id}>
                          {a.name}
                        </option>
                      ))}
                    </select>
                  </label>

                  <label
                    htmlFor="sched-enabled"
                    className="flex flex-col gap-1 text-xs font-medium text-foreground-muted"
                  >
                    <span>Status</span>
                    <select
                      id="sched-enabled"
                      value={enabledFilter}
                      onChange={(e) => {
                        setEnabledFilter(e.target.value as EnabledFilter);
                        resetPaging();
                      }}
                      className="w-40 rounded-lg border border-border bg-surface px-3 py-1.5 text-sm text-foreground outline-none transition-[border-color] duration-150 focus-visible:border-accent focus-visible:ring-2 focus-visible:ring-accent"
                    >
                      <option value="all">All</option>
                      <option value="enabled">Enabled</option>
                      <option value="paused">Paused</option>
                    </select>
                  </label>

                  {hasFilters ? (
                    <button
                      type="button"
                      onClick={() => {
                        setAssistantId('');
                        setEnabledFilter('all');
                        resetPaging();
                      }}
                      className="lc-btn-secondary ml-auto min-h-[34px] px-3 text-xs"
                    >
                      Clear filters
                    </button>
                  ) : null}
                </form>
              </div>
            ) : null}

            <ScheduleListBody
              query={schedules}
              hasFilters={hasFilters}
              assistantName={assistantName}
              onToggleEnabled={onToggleEnabled}
              onRunNow={onRunNow}
              togglingId={
                pause.isPending ? pause.variables : resume.isPending ? resume.variables : null
              }
              runningId={runNow.isPending ? runNow.variables : null}
            />
          </div>
        </ScrollArea>
      </div>

      {showPagination ? (
        <Pagination
          label="Schedule pagination"
          page={cursorStack.length}
          canPrev={cursorStack.length > 1}
          canNext={Boolean(schedules.data?.next_cursor)}
          onPrev={prevPage}
          onNext={nextPage}
        />
      ) : null}
    </div>
  );
}

type SchedulesQuery = ReturnType<typeof useSchedules>;

function ScheduleListBody({
  query,
  hasFilters,
  assistantName,
  onToggleEnabled,
  onRunNow,
  togglingId,
  runningId,
}: {
  query: SchedulesQuery;
  hasFilters: boolean;
  assistantName: (id: string) => string;
  onToggleEnabled: (schedule: Schedule) => void;
  onRunNow: (schedule: Schedule) => void;
  togglingId: string | null | undefined;
  runningId: string | null | undefined;
}) {
  if (query.isPending) return <SkeletonRows label="Loading schedules…" />;
  if (query.isError) {
    return (
      <ErrorState
        title="Couldn’t load schedules"
        error={query.error}
        onRetry={() => void query.refetch()}
        busy={query.isFetching}
      />
    );
  }

  if (query.data.items.length === 0) {
    return hasFilters ? (
      <EmptyState
        icon="filter"
        title="No matching schedules"
        message="No schedules match these filters. Clear a filter to see them all."
      />
    ) : (
      <EmptyState
        icon="calendar"
        title="No schedules yet"
        message="Create a schedule to run one of your assistants automatically on a cadence."
        action={
          <Link to="/schedules/new" className="lc-btn-primary">
            <Icon name="plus" className="shrink-0" aria-hidden="true" />
            New schedule
          </Link>
        }
      />
    );
  }

  return (
    <div className="lc-surface-card overflow-hidden">
      <div
        aria-hidden="true"
        className="hidden border-b border-border bg-[var(--surface-2)] px-4 py-2 text-xs font-medium text-foreground-muted lg:grid lg:grid-cols-[minmax(0,1.5fr)_7.5rem_7.5rem_7.5rem_15.5rem] lg:items-center lg:gap-4"
      >
        <span>Assistant &amp; cadence</span>
        <span>Status</span>
        <span>Next run</span>
        <span>Last run</span>
        <span className="text-right">Actions</span>
      </div>
      <ul aria-label="Schedules" className="divide-y divide-border">
        {query.data.items.map((schedule) => (
          <li key={schedule.id}>
            <ScheduleRow
              schedule={schedule}
              assistantName={assistantName(schedule.assistant_id)}
              onToggleEnabled={onToggleEnabled}
              onRunNow={onRunNow}
              toggling={togglingId === schedule.id}
              running={runningId === schedule.id}
            />
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Build an id → assistant-name lookup, falling back to a short id. */
function nameLookup(assistants: Assistant[] | undefined): (id: string) => string {
  const map = new Map((assistants ?? []).map((a) => [a.id, a.name]));
  return (id: string) => map.get(id) ?? `Assistant ${id.slice(0, 8)}`;
}
