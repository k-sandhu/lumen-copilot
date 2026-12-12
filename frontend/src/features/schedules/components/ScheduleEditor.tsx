/**
 * ScheduleEditor (#237, AC-1/AC-4) — the create/edit form for `/schedules/new`
 * and `/schedules/{id}`. Pick the assistant (GET /assistants), build the cadence
 * (cron or structured) with a validated timezone, set input params + the delivery
 * destination + overlap policy, and save.
 *
 * Validation (AC-4): cron/timezone are validated client-side with friendly
 * messages BEFORE the round-trip; a server 422 (INV-8, `invalid_cron` /
 * `invalid_timezone`) is mapped back onto the matching field so the message is
 * actionable, not a raw status. Every async surface has its own state: the head
 * load (loading / error+retry / success), the assistant roster (loading / empty /
 * error), and the save mutation (busy / error banner) — no blank panes.
 */
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { ApiError } from '@/api';
import type { Schedule } from '@/api';
import { Icon } from '@/ui';
import { describeCadence } from '../model/cadence';
import {
  useAssistantsList,
  useCreateSchedule,
  useDeleteSchedule,
  useSchedule,
  useUpdateSchedule,
} from '../model/queries';
import {
  DIGEST_OPTIONS,
  OVERLAP_OPTIONS,
  emptyForm,
  formFromSchedule,
  isValid,
  toCreateBody,
  toUpdateBody,
  validateForm,
  type ScheduleFormErrors,
  type ScheduleFormState,
} from '../model/form';
import { CadenceInput } from './CadenceInput';
import { TimezoneInput } from './TimezoneInput';
import { ParamsEditor } from './ParamsEditor';
import { ErrorState, SkeletonRows } from './StateViews';

interface ScheduleEditorProps {
  /** The schedule id in edit mode; null for `/schedules/new`. */
  scheduleId: string | null;
}

export function ScheduleEditor({ scheduleId }: ScheduleEditorProps) {
  const detail = useSchedule(scheduleId);

  if (scheduleId !== null) {
    if (detail.isPending) {
      return (
        <div className="mx-auto max-w-4xl px-6 py-6">
          <SkeletonRows count={4} label="Loading schedule…" />
        </div>
      );
    }
    if (detail.isError) {
      return (
        <div className="mx-auto max-w-4xl px-6 py-6">
          <ErrorState
            title="Couldn’t load schedule"
            error={detail.error}
            onRetry={() => void detail.refetch()}
            busy={detail.isFetching}
          />
        </div>
      );
    }
  }

  return (
    <EditorForm
      key={scheduleId ?? 'new'}
      scheduleId={scheduleId}
      initial={detail.data ? formFromSchedule(detail.data) : emptyForm()}
      current={detail.data ?? null}
    />
  );
}

function EditorForm({
  scheduleId,
  initial,
  current,
}: {
  scheduleId: string | null;
  initial: ScheduleFormState;
  current: Schedule | null;
}) {
  const navigate = useNavigate();
  const assistants = useAssistantsList();
  const create = useCreateSchedule();
  const update = useUpdateSchedule(scheduleId ?? '');
  const remove = useDeleteSchedule();

  const [form, setForm] = useState<ScheduleFormState>(initial);
  const [errors, setErrors] = useState<ScheduleFormErrors>({});
  const [formError, setFormError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const assistantRef = useRef<HTMLSelectElement>(null);
  const deleteInFlight = useRef(false);

  const isNew = scheduleId === null;
  const busy = create.isPending || update.isPending || remove.isPending;
  const assistantName =
    assistants.data?.items.find((a) => a.id === (current?.assistant_id ?? form.assistantId))
      ?.name ?? null;

  const set = <K extends keyof ScheduleFormState>(key: K, value: ScheduleFormState[K]) => {
    setForm((f) => ({ ...f, [key]: value }));
    setSaved(false);
  };

  /** Map a server 422 problem onto the matching field (INV-8). */
  const applyProblem = (error: unknown) => {
    if (error instanceof ApiError && error.problem) {
      const code = error.problem.code;
      if (code === 'invalid_cron') {
        setErrors((e) => ({ ...e, cadence: error.displayMessage || 'Invalid cron expression.' }));
      } else if (code === 'invalid_timezone') {
        setErrors((e) => ({ ...e, timezone: error.displayMessage || 'Unknown timezone.' }));
      }
      setFormError(error.displayMessage);
    } else {
      setFormError('Something went wrong. Please try again.');
    }
  };

  const handleSave = () => {
    setFormError(null);
    const validation = validateForm(form);
    setErrors(validation);
    if (!isValid(validation)) {
      if (validation.assistantId) assistantRef.current?.focus();
      return;
    }

    if (isNew) {
      create.mutate(toCreateBody(form), {
        onSuccess: (s) => navigate(`/schedules/${s.id}`),
        onError: applyProblem,
      });
    } else {
      update.mutate(toUpdateBody(form), {
        onSuccess: () => setSaved(true),
        onError: applyProblem,
      });
    }
  };

  const handleRequestDelete = () => {
    if (isNew || !scheduleId) return;
    setDeleteError(null);
    setConfirmingDelete(true);
  };

  const handleCancelDelete = () => {
    if (remove.isPending) return;
    setConfirmingDelete(false);
    setDeleteError(null);
  };

  const handleConfirmDelete = () => {
    if (isNew || !scheduleId || deleteInFlight.current) return;
    deleteInFlight.current = true;
    setDeleteError(null);
    remove.mutate(scheduleId, {
      onSuccess: () => {
        setConfirmingDelete(false);
        navigate('/schedules', {
          replace: true,
          state: {
            notice: assistantName ? `Deleted schedule for ${assistantName}.` : 'Schedule deleted.',
          },
        });
      },
      onError: (err) => {
        setDeleteError(deleteScheduleErrorMessage(err));
      },
      onSettled: () => {
        deleteInFlight.current = false;
      },
    });
  };

  const deleteTitle = assistantName
    ? `Delete schedule for “${assistantName}”?`
    : 'Delete this schedule?';
  const cadenceSummary = current
    ? `${describeCadence(current.cadence)} (${current.timezone})`
    : null;
  const deleteDescription = cadenceSummary
    ? `This permanently deletes the ${cadenceSummary} schedule${
        assistantName ? ` for “${assistantName}”` : ''
      }. Future runs and inbox deliveries will stop, and this can’t be undone.`
    : 'This permanently deletes this schedule. Future runs and inbox deliveries will stop, and this can’t be undone.';

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="lc-page-header">
        <div className="lc-page-header__inner mx-auto max-w-4xl">
          <div className="min-w-0">
            <h1 className="lc-page-header__title">{isNew ? 'New schedule' : 'Edit schedule'}</h1>
            <p className="lc-page-header__sub">
              {isNew
                ? 'Run one of your assistants automatically on a cadence.'
                : 'Adjust the cadence, timezone, inputs, or delivery.'}
            </p>
          </div>
          {current ? (
            <div className="lc-page-header__actions">
              <span
                className={
                  current.enabled
                    ? 'inline-flex items-center rounded-full border border-ok/30 bg-ok/15 px-3 py-1 text-xs font-semibold text-ok'
                    : 'inline-flex items-center rounded-full border border-border bg-[var(--surface-2)] px-3 py-1 text-xs font-semibold text-foreground-muted'
                }
              >
                {current.enabled ? 'Enabled' : 'Paused'}
              </span>
            </div>
          ) : null}
        </div>
      </header>

      <div className="min-h-0 flex-1 overflow-y-auto">
        <form
          className="mx-auto max-w-4xl space-y-5 px-6 py-6"
          onSubmit={(e) => {
            e.preventDefault();
            handleSave();
          }}
          noValidate
        >
          {formError ? (
            <p
              role="alert"
              className="flex items-start gap-2 rounded-lg border border-danger/40 bg-danger/10 p-3.5 text-sm text-danger"
            >
              <Icon name="alert-triangle" className="mt-px shrink-0" aria-hidden="true" />
              <span>{formError}</span>
            </p>
          ) : null}
          {saved ? (
            <p
              role="status"
              className="rounded-lg border border-ok/40 bg-ok/10 p-3.5 text-sm font-medium text-ok"
            >
              Saved.
            </p>
          ) : null}

          {/* --- Assistant --- */}
          <WorkspacePanel
            workspace="schedules"
            panel="assistant"
            label="Schedule assistant"
            canHide={!errors.assistantId}
          >
            <section className="lc-surface-card space-y-2.5 p-5">
              <label
                htmlFor="sched-form-assistant"
                className="block text-sm font-semibold tracking-tight"
              >
                Assistant<span className="text-danger"> *</span>
              </label>
              <AssistantSelect
                selectRef={assistantRef}
                value={form.assistantId}
                disabled={busy || !isNew}
                isPending={assistants.isPending}
                isError={assistants.isError}
                items={assistants.data?.items}
                onRetry={() => void assistants.refetch()}
                onChange={(id) => {
                  set('assistantId', id);
                  if (errors.assistantId) setErrors((e) => ({ ...e, assistantId: undefined }));
                }}
                error={errors.assistantId}
              />
              {!isNew ? (
                <p className="text-xs text-foreground-muted">
                  The assistant is fixed for an existing schedule. Create a new schedule to run a
                  different one.
                </p>
              ) : null}
            </section>
          </WorkspacePanel>

          {/* --- Cadence + timezone --- */}
          <WorkspacePanel
            workspace="schedules"
            panel="cadence"
            label="Schedule cadence"
            canHide={!errors.cadence && !errors.timezone}
          >
            <section className="lc-surface-card space-y-4 p-5">
              <h2 className="text-sm font-semibold tracking-tight">Cadence &amp; timezone</h2>
              <CadenceInput
                value={form.cadence}
                disabled={busy}
                error={errors.cadence}
                onChange={(cadence) => {
                  set('cadence', cadence);
                  if (errors.cadence) setErrors((e) => ({ ...e, cadence: undefined }));
                }}
              />
              <TimezoneInput
                value={form.timezone}
                disabled={busy}
                error={errors.timezone}
                onChange={(tz) => {
                  set('timezone', tz);
                  if (errors.timezone) setErrors((e) => ({ ...e, timezone: undefined }));
                }}
              />
            </section>
          </WorkspacePanel>

          {/* --- Inputs --- */}
          <WorkspacePanel workspace="schedules" panel="inputs" label="Schedule inputs">
            <section className="lc-surface-card space-y-2.5 p-5">
              <h2 className="text-sm font-semibold tracking-tight">Inputs</h2>
              <ParamsEditor
                rows={form.params}
                disabled={busy}
                onChange={(rows) => set('params', rows)}
              />
            </section>
          </WorkspacePanel>

          {/* --- Delivery --- */}
          <WorkspacePanel workspace="schedules" panel="delivery" label="Schedule delivery">
            <section className="lc-surface-card space-y-3 p-5">
              <h2 className="text-sm font-semibold tracking-tight">Delivery</h2>
              <label className="flex items-center gap-2.5 text-sm">
                <input
                  type="checkbox"
                  checked={form.deliverInbox}
                  disabled={busy}
                  onChange={(e) => set('deliverInbox', e.target.checked)}
                  className="lc-switch"
                />
                Land completed runs in the in-app run inbox
              </label>
              <label
                htmlFor="sched-digest"
                className="flex flex-col gap-1 text-xs font-medium text-foreground-muted"
              >
                <span>Digest</span>
                <select
                  id="sched-digest"
                  value={form.digest}
                  disabled={busy}
                  onChange={(e) => set('digest', e.target.value as ScheduleFormState['digest'])}
                  className="w-52 rounded-lg border border-border bg-surface px-3 py-1.5 text-sm text-foreground outline-none transition-[border-color] duration-150 focus-visible:border-accent focus-visible:ring-2 focus-visible:ring-accent"
                >
                  {DIGEST_OPTIONS.map((o) => (
                    <option key={o.value} value={o.value}>
                      {o.label}
                    </option>
                  ))}
                </select>
              </label>
              <p className="text-xs text-foreground-muted">
                External channels (email / Slack) aren’t configured here yet — runs land in-app.
              </p>
            </section>
          </WorkspacePanel>

          {/* --- Overlap --- */}
          <WorkspacePanel workspace="schedules" panel="overlap" label="Schedule overlap">
            <section className="lc-surface-card space-y-2.5 p-5">
              <label htmlFor="sched-overlap" className="block text-sm font-semibold tracking-tight">
                When a run is still active
              </label>
              <select
                id="sched-overlap"
                value={form.overlapPolicy}
                disabled={busy}
                onChange={(e) =>
                  set('overlapPolicy', e.target.value as ScheduleFormState['overlapPolicy'])
                }
                className="w-full max-w-md rounded-lg border border-border bg-surface px-3 py-2 text-sm text-foreground outline-none transition-[border-color] duration-150 focus-visible:border-accent focus-visible:ring-2 focus-visible:ring-accent"
              >
                {OVERLAP_OPTIONS.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label} — {o.hint}
                  </option>
                ))}
              </select>
            </section>
          </WorkspacePanel>

          {/* --- Enabled --- */}
          <WorkspacePanel workspace="schedules" panel="enabled" label="Schedule activation">
            <section className="lc-surface-card p-5">
              <label className="flex items-center gap-2.5 text-sm font-medium">
                <input
                  type="checkbox"
                  checked={form.enabled}
                  disabled={busy}
                  onChange={(e) => set('enabled', e.target.checked)}
                  className="lc-switch"
                />
                {isNew ? 'Start firing immediately' : 'Enabled'}
              </label>
            </section>
          </WorkspacePanel>

          {/* --- Actions --- */}
          <div className="lc-surface-card flex flex-wrap items-center gap-2.5 p-4">
            <button type="submit" disabled={busy} className="lc-btn-primary">
              <Icon name="check" className="shrink-0" />
              {isNew
                ? create.isPending
                  ? 'Creating…'
                  : 'Create schedule'
                : update.isPending
                  ? 'Saving…'
                  : 'Save'}
            </button>

            {!isNew ? (
              <button
                type="button"
                onClick={handleRequestDelete}
                disabled={busy}
                className="lc-btn-secondary border-danger/50 text-danger hover:bg-danger/10"
              >
                <Icon name="trash" className="shrink-0" aria-hidden="true" />
                {remove.isPending ? 'Deleting…' : 'Delete'}
              </button>
            ) : null}

            <button
              type="button"
              onClick={() => navigate('/schedules')}
              disabled={busy}
              className="lc-btn-secondary ml-auto"
            >
              Back to schedules
            </button>
          </div>
        </form>
      </div>

      {!isNew ? (
        <ConfirmDialog
          open={confirmingDelete}
          title={deleteTitle}
          description={deleteDescription}
          confirmLabel="Delete schedule"
          tone="danger"
          initialFocus="cancel"
          busy={remove.isPending}
          busyLabel="Deleting…"
          error={deleteError}
          onConfirm={handleConfirmDelete}
          onCancel={handleCancelDelete}
        />
      ) : null}
    </div>
  );
}

function deleteScheduleErrorMessage(error: unknown): string {
  const status = error instanceof ApiError ? error.status : 0;
  if (status === 401) {
    return 'Couldn’t delete: your session expired. Sign in again.';
  }
  if (status === 403) {
    return 'Couldn’t delete: you don’t have permission to delete this schedule.';
  }
  if (status === 404) {
    return 'Couldn’t delete: this schedule no longer exists, or you don’t have access to it.';
  }
  if (status === 409) {
    const detail =
      error instanceof ApiError && error.problem?.detail ? ` ${error.problem.detail}` : '';
    return `Couldn’t delete: this schedule has an active run or conflicting state.${detail} Try again.`;
  }
  const detail =
    error instanceof ApiError && error.problem?.detail ? ` ${error.problem.detail}` : '';
  return `Couldn’t delete this schedule.${detail} Try again.`;
}

function AssistantSelect({
  selectRef,
  value,
  disabled,
  isPending,
  isError,
  items,
  onChange,
  onRetry,
  error,
}: {
  selectRef: React.Ref<HTMLSelectElement>;
  value: string;
  disabled: boolean;
  isPending: boolean;
  isError: boolean;
  items: Array<{ id: string; name: string }> | undefined;
  onChange: (id: string) => void;
  onRetry: () => void;
  error?: string;
}) {
  if (isPending) {
    return (
      <div
        role="status"
        aria-label="Loading assistants"
        className="lc-skeleton"
        style={{ width: '50%' }}
      />
    );
  }
  if (isError) {
    return (
      <div className="space-y-1 text-sm">
        <p className="text-danger">Couldn’t load your assistants.</p>
        <button
          type="button"
          onClick={onRetry}
          className="rounded-md border border-border px-2.5 py-1 text-sm hover:bg-surface-muted"
        >
          Retry
        </button>
      </div>
    );
  }
  if (!items || items.length === 0) {
    return (
      <p className="rounded-md border border-border bg-surface-muted p-3 text-xs text-foreground-muted">
        You have no assistants yet. Create one first, then schedule it.
      </p>
    );
  }
  return (
    <>
      <select
        id="sched-form-assistant"
        ref={selectRef}
        value={value}
        disabled={disabled}
        aria-invalid={error ? true : undefined}
        aria-describedby={error ? 'sched-form-assistant-error' : undefined}
        onChange={(e) => onChange(e.target.value)}
        className="w-full max-w-sm rounded-lg border border-border bg-surface px-3 py-2 text-sm text-foreground outline-none transition-[border-color] duration-150 focus-visible:border-accent focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-60 aria-[invalid=true]:border-danger"
      >
        <option value="">Select an assistant…</option>
        {items.map((a) => (
          <option key={a.id} value={a.id}>
            {a.name}
          </option>
        ))}
      </select>
      {error ? (
        <p id="sched-form-assistant-error" role="alert" className="text-xs text-danger">
          {error}
        </p>
      ) : null}
    </>
  );
}
