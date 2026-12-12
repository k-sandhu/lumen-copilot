/**
 * AssistantEditor (#212, AC-1) — the builder form for `/assistants/new` (create)
 * and `/assistants/{id}` (edit). One form drives create→edit→publish:
 *
 *   • New:  fill the form → "Save draft" POSTs /assistants → navigate to the
 *           `/assistants/{id}` editor (now in edit mode, owner assignable).
 *   • Edit: the head loads (loading / error+retry / success) → change fields →
 *           "Save" PATCHes the head → "Publish" freezes a version (draft →
 *           published), disabled until owner + distinct backup owner are set.
 *
 * Validation (422 / INV-8) surfaces INLINE: a name error under the name field,
 * field-level problem errors mapped where possible, and a general publish/save
 * error banner. A 404/403 on load renders an error state with retry, never a crash
 * (AC-5). Every async surface (detail, member roster, scope lists) has its own
 * loading/empty/error state — no blank panes (AC-3).
 *
 * Server-head sync (#587): the form is local state seeded from the head, so a
 * change to the head made OUTSIDE this form — a rollback from the version panel
 * re-applying an older version's config — must reach it. When the head's config
 * changes and the form has no unsaved edits, the form reloads from the new head and
 * says so (polite live region). With unsaved edits it never resets or saves
 * silently: a conflict alert blocks Save/Publish until the user chooses to load the
 * latest version (discarding their edits) or keep their edits (re-applied on top of
 * the new head, field by field).
 *
 * A11y: labelled inputs, a describedby error wiring on the name field, managed
 * focus to the first invalid field on a failed save; keyboard-navigable throughout.
 */
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { useRef, useState, type ReactNode } from 'react';
import { useNavigate } from 'react-router-dom';
import { ApiError } from '@/api';
import type { Assistant, ChatModelInfo, ProblemFieldError } from '@/api';
import { Icon } from '@/ui';
import { ModelPicker } from '@/features/chat/controls';
import {
  useAssistant,
  useCreateAssistant,
  useMembers,
  useModels,
  usePublishAssistant,
  useUpdateAssistant,
} from '../model/queries';
import { AUTONOMY_OPTIONS, STATUS_LABEL } from '../model/presentation';
import {
  canPublish,
  emptyForm,
  formFromAssistant,
  formConfigKey,
  sameFormConfig,
  toCreateBody,
  toUpdateBody,
  type AssistantFormState,
} from '../model/form';
import { KnowledgeScopePicker } from './KnowledgeScopePicker';
import { ToolAllowlist } from './ToolAllowlist';
import { OwnerPickers } from './OwnerPickers';
import { VersionHistory } from './VersionHistory';
import { TestPanel } from './TestPanel';
import { DeleteAssistant } from './DeleteAssistant';

/**
 * Advisory notes the conversational builder (#213) attaches to a pre-filled draft:
 * clarifying questions to answer before publish, notes about anything the builder
 * omitted (unknown tool / unseeable scope), and warnings about high-risk tools. The
 * editor renders these read-only above the form so the reviewing user sees them
 * inline with the draft they're editing.
 */
export interface DraftAdvisory {
  clarifications: string[];
  notes: string[];
  warnings: string[];
}

interface AssistantEditorProps {
  /** The assistant id in edit mode; null for `/assistants/new` (create). */
  assistantId: string | null;
  /**
   * A pre-filled NEW-mode form (E6-1): when set, the editor starts from this draft
   * instead of `emptyForm()`. Only meaningful when `assistantId` is null — the
   * builder never pre-fills an existing head. Ignored in edit mode.
   */
  initialForm?: AssistantFormState;
  /** Builder advisories (clarifications/notes/warnings) shown above a drafted form. */
  advisory?: DraftAdvisory;
}

export function AssistantEditor({ assistantId, initialForm, advisory }: AssistantEditorProps) {
  const detail = useAssistant(assistantId);

  // In new mode there is nothing to load. In edit mode, gate the form on the
  // head resolving — a 404/403 renders an error state with retry (AC-5).
  if (assistantId !== null) {
    if (detail.isPending) return <EditorSkeleton />;
    if (detail.isError && !detail.data) {
      return <LoadError error={detail.error} onRetry={() => void detail.refetch()} />;
    }
  }

  // Precedence: an existing head (edit mode) → a builder-supplied draft (new mode) →
  // an empty form. `initialForm` only applies when there is no head to load.
  const initial = detail.data ? formFromAssistant(detail.data) : (initialForm ?? emptyForm());

  return (
    <EditorForm
      key={assistantId ?? 'new'}
      assistantId={assistantId}
      initial={initial}
      current={detail.data ?? null}
      reloadHead={async () => {
        const latest = await detail.refetch();
        if (!latest.isSuccess) throw latest.error;
        return latest.data;
      }}
      advisory={assistantId === null ? advisory : undefined}
    />
  );
}

function EditorForm({
  assistantId,
  initial,
  current,
  reloadHead,
  advisory,
}: {
  assistantId: string | null;
  initial: AssistantFormState;
  current: Assistant | null;
  reloadHead: () => Promise<Assistant>;
  advisory?: DraftAdvisory;
}) {
  const navigate = useNavigate();
  const models = useModels();
  const members = useMembers();

  const create = useCreateAssistant();
  const update = useUpdateAssistant(assistantId ?? '');
  const publish = usePublishAssistant(assistantId ?? '');

  const [form, setForm] = useState<AssistantFormState>(initial);
  const [nameError, setNameError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const nameRef = useRef<HTMLInputElement>(null);

  // --- Server-head sync (#587) ---------------------------------------------
  // `baseline` is the server config the local edits are relative to; the form is
  // dirty when it would save something different. `seenServerKey` tracks the last
  // head config this form reconciled, so a NEW head (rollback, another tab's save
  // refetched) is handled exactly once — during render, so no frame ever renders
  // (or saves) the stale form against the new head.
  const serverForm = current ? formFromAssistant(current) : null;
  const serverKey = serverForm ? formConfigKey(serverForm) : null;
  const [baseline, setBaseline] = useState<AssistantFormState>(initial);
  const [seenServerKey, setSeenServerKey] = useState<string | null>(serverKey);
  const [conflict, setConflict] = useState<AssistantFormState | null>(null);
  const [staleSave, setStaleSave] = useState(false);
  const [reloading, setReloading] = useState(false);
  const [resynced, setResynced] = useState<string | null>(null);

  if (serverForm !== null && serverKey !== seenServerKey) {
    setSeenServerKey(serverKey);
    if (sameFormConfig(serverForm, baseline)) {
      // The head is back to what the edits are based on — nothing to reconcile.
      setConflict(null);
    } else if (sameFormConfig(serverForm, form)) {
      // The head now equals the local form (our own save echoing back).
      setBaseline(serverForm);
      setConflict(null);
    } else if (!sameFormConfig(form, baseline)) {
      // Unsaved local edits vs a changed head: never reset or save silently.
      setConflict(serverForm);
    } else {
      // Clean form: follow the new head.
      setForm(serverForm);
      setBaseline(serverForm);
      setConflict(null);
      setSaved(false);
      setResynced(
        current?.version != null
          ? `The editor now shows the latest saved configuration (v${current.version}).`
          : 'The editor now shows the latest saved configuration.',
      );
    }
  }

  const resolveConflict = async (keepEdits: boolean) => {
    let latest = conflict;
    if (staleSave) {
      setReloading(true);
      setFormError(null);
      try {
        latest = formFromAssistant(await reloadHead());
      } catch {
        setFormError('Could not load the latest assistant. Try again to recover your edits.');
        return;
      } finally {
        setReloading(false);
      }
    }
    if (latest === null) return;
    setSeenServerKey(formConfigKey(latest));
    setForm(keepEdits ? reapplyEdits(form, baseline, latest) : latest);
    setBaseline(latest);
    setConflict(null);
    setStaleSave(false);
    setResynced(null);
    setSaved(false);
  };

  const set = <K extends keyof AssistantFormState>(key: K, value: AssistantFormState[K]) => {
    setForm((f) => ({ ...f, [key]: value }));
    setSaved(false);
    setResynced(null);
  };

  const busy = create.isPending || update.isPending || publish.isPending || reloading;
  const blocked = busy || conflict !== null || staleSave;

  const validateName = (): boolean => {
    if (form.name.trim().length === 0) {
      setNameError('Give your assistant a name.');
      nameRef.current?.focus();
      return false;
    }
    setNameError(null);
    return true;
  };

  const applyProblem = (error: unknown) => {
    if (error instanceof ApiError && error.problem) {
      const fieldErrors = error.problem.errors ?? [];
      const nameFieldErr = fieldErrors.find((e: ProblemFieldError) => e.field === 'name');
      if (nameFieldErr) {
        setNameError(nameFieldErr.message);
        nameRef.current?.focus();
      }
      setFormError(error.displayMessage);
    } else {
      setFormError('Something went wrong. Please try again.');
    }
  };

  const handleUpdateError = (error: unknown) => {
    if (error instanceof ApiError && error.problem?.code === 'assistant_head_conflict') {
      setStaleSave(true);
      setSaved(false);
      return;
    }
    applyProblem(error);
  };

  const handleSave = () => {
    if (blocked) return;
    setFormError(null);
    if (!validateName()) return;

    if (assistantId === null) {
      // Create → land on the new assistant's editor so owner/publish become
      // available (owner is server-assigned; edit mode can then set the backup).
      create.mutate(toCreateBody(form), {
        onSuccess: (a) => navigate(`/assistants/${a.id}`),
        onError: applyProblem,
      });
    } else if (current !== null) {
      update.mutate(
        { ...toUpdateBody(form), expectedUpdatedAt: current.updated_at },
        {
          onSuccess: () => setSaved(true),
          onError: handleUpdateError,
        },
      );
    }
  };

  const handlePublish = () => {
    if (current === null || blocked) return;
    setFormError(null);
    if (!validateName()) return;
    // Persist the head first so the published version freezes the latest edits,
    // then publish. Both surface a 422 inline (missing backup owner, INV-8).
    update.mutate(
      { ...toUpdateBody(form), expectedUpdatedAt: current.updated_at },
      {
        onSuccess: () =>
          publish.mutate(
            {},
            {
              onSuccess: () => setSaved(true),
              onError: applyProblem,
            },
          ),
        onError: handleUpdateError,
      },
    );
  };

  const publishable = canPublish(form);
  const isNew = assistantId === null;

  return (
    <div className="flex h-full min-h-0 flex-col">
      <EditorHeader current={current} isNew={isNew} />

      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto max-w-4xl space-y-6 px-6 py-6">
          <form
            className="space-y-5"
            onSubmit={(e) => {
              e.preventDefault();
              handleSave();
            }}
            noValidate
          >
            {advisory ? <DraftAdvisories advisory={advisory} /> : null}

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
            {resynced ? (
              <p
                role="status"
                className="rounded-lg border border-[var(--accent-line)] bg-[var(--accent-weak)] p-3.5 text-sm text-foreground"
              >
                {resynced}
              </p>
            ) : null}
            {conflict || staleSave ? (
              <HeadConflict
                version={current?.version ?? null}
                staleSave={staleSave}
                reloading={reloading}
                onLoadLatest={() => void resolveConflict(false)}
                onKeep={() => void resolveConflict(true)}
              />
            ) : null}

            {/* --- Identity --- */}
            <WorkspacePanel
              workspace="assistants"
              panel="identity"
              label="Assistant identity"
              canHide={!nameError}
            >
              <section className="lc-surface-card space-y-4 p-5">
                <h2 className="text-sm font-semibold tracking-tight">
                  Identity &amp; instructions
                </h2>
                <Field label="Name" htmlFor="assistant-name" required error={nameError}>
                  <input
                    id="assistant-name"
                    ref={nameRef}
                    type="text"
                    value={form.name}
                    maxLength={200}
                    disabled={busy}
                    aria-invalid={nameError ? true : undefined}
                    aria-describedby={nameError ? 'assistant-name-error' : undefined}
                    onChange={(e) => {
                      set('name', e.target.value);
                      if (nameError) setNameError(null);
                    }}
                    placeholder="e.g. Benefits helper…"
                    className="w-full rounded-lg border border-border bg-[var(--surface-2)] px-3 py-2 text-sm text-foreground outline-none transition-[border-color,background-color] duration-150 focus:bg-surface focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-60 aria-[invalid=true]:border-danger"
                  />
                </Field>

                <Field label="Description" htmlFor="assistant-description">
                  <input
                    id="assistant-description"
                    type="text"
                    value={form.description}
                    disabled={busy}
                    onChange={(e) => set('description', e.target.value)}
                    placeholder="A one-line summary shown on the assistant card…"
                    className="w-full rounded-lg border border-border bg-[var(--surface-2)] px-3 py-2 text-sm text-foreground outline-none transition-[border-color,background-color] duration-150 focus:bg-surface focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-60"
                  />
                </Field>

                <Field
                  label="Instructions"
                  htmlFor="assistant-instructions"
                  hint="Plain-language guidance injected at run time (persona / role). Grounding and citation rules are always enforced."
                >
                  <textarea
                    id="assistant-instructions"
                    value={form.instructions}
                    disabled={busy}
                    rows={5}
                    onChange={(e) => set('instructions', e.target.value)}
                    placeholder="You are a friendly benefits assistant. Answer from the HR handbook and cite the policy you used…"
                    className="w-full resize-y rounded-lg border border-border bg-[var(--surface-2)] px-3 py-2 text-sm text-foreground outline-none transition-[border-color,background-color] duration-150 focus:bg-surface focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-60"
                  />
                </Field>
              </section>
            </WorkspacePanel>

            {/* --- Model --- */}
            <WorkspacePanel workspace="assistants" panel="model" label="Assistant model">
              <section className="lc-surface-card space-y-3 p-5">
                <h2 className="text-sm font-semibold tracking-tight">Model</h2>
                <ModelSelect
                  models={models.data?.items}
                  isPending={models.isPending}
                  isError={models.isError}
                  value={form.model}
                  disabled={busy}
                  onChange={(id) => set('model', id)}
                />
              </section>
            </WorkspacePanel>

            {/* --- Knowledge scope --- */}
            <WorkspacePanel workspace="assistants" panel="knowledge" label="Assistant knowledge">
              <section className="lc-surface-card space-y-3 p-5">
                <h2 className="text-sm font-semibold tracking-tight">Knowledge</h2>
                <KnowledgeScopePicker
                  value={form.knowledgeScope}
                  disabled={busy}
                  onChange={(scope) => set('knowledgeScope', scope)}
                />
              </section>
            </WorkspacePanel>

            {/* --- Tools --- */}
            <WorkspacePanel workspace="assistants" panel="tools" label="Assistant tools">
              <section className="lc-surface-card p-5">
                <ToolAllowlist
                  value={form.toolAllowlist}
                  disabled={busy}
                  onChange={(tools) => set('toolAllowlist', tools)}
                />
              </section>
            </WorkspacePanel>

            {/* --- Autonomy --- */}
            <WorkspacePanel workspace="assistants" panel="autonomy" label="Assistant autonomy">
              <section className="lc-surface-card space-y-2 p-5">
                <Field label="Autonomy" htmlFor="assistant-autonomy" hint={autonomyHint(form)}>
                  <select
                    id="assistant-autonomy"
                    value={form.autonomyLevel}
                    disabled={busy}
                    onChange={(e) =>
                      set('autonomyLevel', e.target.value as AssistantFormState['autonomyLevel'])
                    }
                    className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm text-foreground outline-none transition-[border-color] duration-150 focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-60"
                  >
                    {AUTONOMY_OPTIONS.map((o) => (
                      <option key={o.value} value={o.value}>
                        {o.label}
                      </option>
                    ))}
                  </select>
                </Field>
              </section>
            </WorkspacePanel>

            {/* --- Ownership --- */}
            <WorkspacePanel workspace="assistants" panel="ownership" label="Assistant ownership">
              <section className="lc-surface-card space-y-3 p-5">
                <h2 className="text-sm font-semibold tracking-tight">Ownership</h2>
                {isNew ? (
                  <p className="rounded-md bg-[var(--surface-2)] p-3 text-xs text-foreground-muted">
                    You’ll be set as the owner when you save the draft. Set a backup owner then to
                    enable publishing.
                  </p>
                ) : (
                  <OwnerPickers
                    owner={form.owner || null}
                    backupOwner={form.backupOwner || null}
                    onOwnerChange={(id) => set('owner', id ?? '')}
                    onBackupChange={(id) => set('backupOwner', id ?? '')}
                    members={members.data?.items}
                    isPending={members.isPending}
                    isForbidden={members.isForbidden}
                    isError={members.isError}
                    error={members.error}
                    onRetry={() => void members.refetch()}
                    disabled={busy}
                  />
                )}
              </section>
            </WorkspacePanel>

            {/* --- Actions --- */}
            <div className="lc-surface-card space-y-2 p-4">
              <div className="flex flex-wrap items-center gap-2.5">
                <button type="submit" disabled={blocked} className="lc-btn-primary">
                  <Icon name="check" className="shrink-0" />
                  {isNew
                    ? create.isPending
                      ? 'Creating…'
                      : 'Save draft'
                    : update.isPending
                      ? 'Saving…'
                      : 'Save'}
                </button>

                {!isNew ? (
                  <button
                    type="button"
                    onClick={handlePublish}
                    disabled={blocked || !publishable}
                    title={
                      publishable
                        ? undefined
                        : 'Set an owner and a distinct backup owner to publish.'
                    }
                    className="lc-btn-secondary border-[var(--accent-line)] text-[var(--accent-strong)]"
                  >
                    <Icon name="send" className="shrink-0" />
                    {publish.isPending ? 'Publishing…' : 'Publish'}
                  </button>
                ) : null}

                <button
                  type="button"
                  onClick={() => navigate('/assistants')}
                  disabled={busy}
                  className="lc-btn-secondary ml-auto"
                >
                  Back to library
                </button>
              </div>

              {!isNew && !publishable ? (
                <p className="text-xs text-foreground-muted">
                  Publishing needs an owner and a distinct backup owner (ADR-0011 §4).
                </p>
              ) : null}
            </div>
          </form>

          {/* Test/preview/debug (#215) — edit mode only; a draft with no id cannot be
            tested. Runs the working config with write-tier tools simulated/denied —
            no real side effect — and shows the debug trace. */}
          {!isNew && assistantId ? (
            <WorkspacePanel workspace="assistants" panel="test" label="Test assistant">
              <div className="lc-surface-card p-5">
                <TestPanel assistantId={assistantId} />
              </div>
            </WorkspacePanel>
          ) : null}

          {/* Version history + rollback (#214) — edit mode only; a draft with no id
            has no history to show. Publishing above appends a version here. */}
          {!isNew && current ? (
            <WorkspacePanel
              workspace="assistants"
              panel="versions"
              label="Assistant version history"
            >
              <div className="lc-surface-card p-5">
                <VersionHistory assistant={current} members={members.data?.items} />
              </div>
            </WorkspacePanel>
          ) : null}

          {/* Delete (#601) — owner/admin only; a never-published draft is deletable,
            a published one explains why not. Renders nothing for anyone else. */}
          {!isNew && current ? <DeleteAssistant assistant={current} /> : null}
        </div>
      </div>
    </div>
  );
}

/**
 * The builder's advisories for a drafted config (E6-1, #213), shown read-only above
 * the pre-filled form: warnings (high-risk tools) first, then clarifying questions
 * to resolve before publish, then notes about anything the builder omitted. Each
 * block is only rendered when non-empty, so a clean draft shows nothing.
 */
function DraftAdvisories({ advisory }: { advisory: DraftAdvisory }) {
  const { clarifications, notes, warnings } = advisory;
  if (clarifications.length === 0 && notes.length === 0 && warnings.length === 0) {
    return null;
  }
  return (
    <div className="space-y-2" data-testid="draft-advisories">
      {warnings.length > 0 ? (
        <section
          role="alert"
          className="rounded-md border border-warn/40 bg-warn/10 p-3 text-sm text-warn"
        >
          <p className="mb-1 flex items-center gap-1.5 font-medium">
            <Icon name="alert-triangle" className="shrink-0" aria-hidden="true" />
            Review before publishing
          </p>
          <ul className="list-disc space-y-0.5 pl-5">
            {warnings.map((w) => (
              <li key={w}>{w}</li>
            ))}
          </ul>
        </section>
      ) : null}

      {clarifications.length > 0 ? (
        <section className="rounded-md border border-accent/40 bg-accent/10 p-3 text-sm">
          <p className="mb-1 flex items-center gap-1.5 font-medium text-accent">
            <Icon name="sparkles" className="shrink-0" aria-hidden="true" />A few questions to
            answer
          </p>
          <ul className="list-disc space-y-0.5 pl-5 text-foreground">
            {clarifications.map((q) => (
              <li key={q}>{q}</li>
            ))}
          </ul>
        </section>
      ) : null}

      {notes.length > 0 ? (
        <section className="rounded-md border border-border bg-surface-muted p-3 text-xs text-foreground-muted">
          <p className="mb-1 font-medium">The builder adjusted your draft</p>
          <ul className="list-disc space-y-0.5 pl-5">
            {notes.map((n) => (
              <li key={n}>{n}</li>
            ))}
          </ul>
        </section>
      ) : null}
    </div>
  );
}

/**
 * The head changed on the server while the form had unsaved edits (#587). An inline
 * alert: Save/Publish stay disabled until one of the two explicit choices is made,
 * so a stale form can't overwrite the new head by accident.
 */
function HeadConflict({
  version,
  staleSave,
  reloading,
  onLoadLatest,
  onKeep,
}: {
  version: number | null;
  staleSave: boolean;
  reloading: boolean;
  onLoadLatest: () => void;
  onKeep: () => void;
}) {
  return (
    <section
      role="alert"
      aria-labelledby="assistant-head-conflict-title"
      className="space-y-2 rounded-md border border-warn/40 bg-warn/10 p-3 text-sm"
    >
      <p
        id="assistant-head-conflict-title"
        className="flex items-center gap-1.5 font-medium text-warn"
      >
        <Icon name="alert-triangle" className="shrink-0" aria-hidden="true" />
        This assistant changed on the server
      </p>
      <p className="text-foreground">
        {staleSave
          ? 'This assistant was updated in another tab or by another editor. Reload the latest version before saving.'
          : version != null
            ? `The saved configuration is now v${version}. Saving and publishing are paused until you choose.`
            : 'The saved configuration changed. Saving and publishing are paused until you choose.'}
      </p>
      <div className="flex flex-wrap gap-2">
        <button
          type="button"
          onClick={onLoadLatest}
          disabled={reloading}
          className="lc-btn-primary"
        >
          Load the latest version (discard my edits)
        </button>
        <button type="button" onClick={onKeep} disabled={reloading} className="lc-btn-secondary">
          Keep my edits
        </button>
      </div>
    </section>
  );
}

/**
 * Field-wise re-application of local edits onto a new server head: a field the
 * user changed (vs the baseline they started from) keeps their value; every other
 * field takes the new head's value.
 */
function reapplyEdits(
  form: AssistantFormState,
  baseline: AssistantFormState,
  head: AssistantFormState,
): AssistantFormState {
  const next: AssistantFormState = { ...head };
  (Object.keys(form) as (keyof AssistantFormState)[]).forEach((key) => {
    if (JSON.stringify(form[key]) !== JSON.stringify(baseline[key])) {
      (next as unknown as Record<string, unknown>)[key] = form[key];
    }
  });
  return next;
}

function EditorHeader({ current, isNew }: { current: Assistant | null; isNew: boolean }) {
  return (
    <header className="lc-page-header">
      <div className="lc-page-header__inner mx-auto max-w-4xl">
        <div className="min-w-0">
          <h1 className="lc-page-header__title">{isNew ? 'New assistant' : 'Edit assistant'}</h1>
          <p className="lc-page-header__sub">
            {isNew
              ? 'Describe what it does and pick what it can read — no code required.'
              : 'Refine the working draft, then publish a version to make it usable.'}
          </p>
        </div>
        {current ? (
          <div className="lc-page-header__actions">
            <span className="inline-flex items-center rounded-full border border-border bg-[var(--surface-2)] px-3 py-1 text-xs font-semibold text-foreground-muted tabular-nums">
              {STATUS_LABEL[current.status]}
              {current.version != null ? ` · v${current.version}` : ''}
            </span>
          </div>
        ) : null}
      </div>
    </header>
  );
}

function autonomyHint(form: AssistantFormState): string {
  return AUTONOMY_OPTIONS.find((o) => o.value === form.autonomyLevel)?.hint ?? '';
}

/**
 * The model picker with its own states. Reuses the chat ModelPicker (presentational)
 * and adds a "smart default" option so the assistant can defer to the server default.
 */
function ModelSelect({
  models,
  isPending,
  isError,
  value,
  disabled,
  onChange,
}: {
  models: ChatModelInfo[] | undefined;
  isPending: boolean;
  isError: boolean;
  value: string;
  disabled: boolean;
  onChange: (id: string) => void;
}) {
  if (isPending) {
    return (
      <div
        role="status"
        aria-label="Loading models"
        className="lc-skeleton"
        style={{ width: '50%' }}
      />
    );
  }
  if (isError || !models || models.length === 0) {
    // Degrade gracefully: a free-text model id keeps the form usable even if the
    // registry is unavailable, and "smart default" is always valid.
    return (
      <div className="space-y-1">
        <p className="text-xs text-foreground-muted">
          Model registry unavailable — the assistant will use the smart server default.
        </p>
      </div>
    );
  }
  return (
    <div className="flex flex-wrap items-center gap-2">
      <label className="flex items-center gap-2">
        <span className="text-sm text-foreground-muted">Use</span>
        <select
          aria-label="Model default"
          value={value === '' ? 'default' : 'pick'}
          disabled={disabled}
          onChange={(e) => onChange(e.target.value === 'default' ? '' : (models[0]?.id ?? ''))}
          className="rounded-md border border-border bg-surface px-2 py-1.5 text-sm outline-none focus-visible:ring-2 focus-visible:ring-accent"
        >
          <option value="default">Smart default</option>
          <option value="pick">A specific model</option>
        </select>
      </label>
      {value !== '' ? (
        <ModelPicker models={models} value={value} disabled={disabled} onChange={onChange} />
      ) : null}
    </div>
  );
}

function Field({
  label,
  htmlFor,
  hint,
  required,
  error,
  children,
}: {
  label: string;
  htmlFor: string;
  hint?: string;
  required?: boolean;
  error?: string | null;
  children: ReactNode;
}) {
  return (
    <div className="min-w-0">
      <label htmlFor={htmlFor} className="mb-1 block text-sm font-medium">
        {label}
        {required ? <span className="text-danger"> *</span> : null}
      </label>
      {children}
      {error ? (
        <p id={`${htmlFor}-error`} role="alert" className="mt-1 text-xs text-danger">
          {error}
        </p>
      ) : hint ? (
        <p className="mt-1 text-xs text-foreground-muted">{hint}</p>
      ) : null}
    </div>
  );
}

function EditorSkeleton() {
  return (
    <div
      role="status"
      aria-busy="true"
      aria-live="polite"
      className="mx-auto max-w-4xl space-y-4 px-6 py-6"
    >
      <span className="sr-only">Loading assistant…</span>
      {[0, 1, 2, 3, 4].map((i) => (
        <div key={i} className="lc-surface-card space-y-2.5 p-5" aria-hidden="true">
          <div className="lc-skeleton" style={{ width: '25%' }} />
          <div className="lc-skeleton" style={{ width: '100%', height: 36 }} />
        </div>
      ))}
    </div>
  );
}

function LoadError({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  const status = error instanceof ApiError ? error.status : 0;
  const notFound = status === 404;
  const unauthorized = status === 401;
  const message = notFound
    ? 'This assistant doesn’t exist, or you don’t have access to it.'
    : unauthorized
      ? 'Your session expired. Sign in again to edit assistants.'
      : error instanceof ApiError
        ? error.displayMessage || 'Could not load this assistant.'
        : 'Could not load this assistant.';

  return (
    <div className="mx-auto max-w-4xl px-6 py-6">
      <div
        role="alert"
        className="flex flex-col items-center gap-3 rounded-xl border border-danger/40 bg-danger/10 p-8 text-center"
      >
        <Icon name="alert-triangle" aria-hidden="true" className="text-danger" />
        <p className="text-sm font-semibold text-danger">Couldn’t load assistant</p>
        <p className="max-w-sm text-sm text-foreground-muted">{message}</p>
        {!unauthorized && !notFound ? (
          <button type="button" onClick={onRetry} className="lc-btn-secondary">
            Retry
          </button>
        ) : null}
      </div>
    </div>
  );
}
