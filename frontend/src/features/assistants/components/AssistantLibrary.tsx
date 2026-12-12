/**
 * AssistantLibrary (#212, AC-2/AC-3) — the `/assistants` screen body: a grid of
 * assistant cards with search/filter, a "New assistant" CTA, and the "Start chat"
 * flow that creates a chat session bound to the assistant and navigates to chat.
 *
 * Implements EVERY async state (frontend/AGENTS.md "every state, not just
 * success"):
 *   loading → a card skeleton grid
 *   error   → an actionable message with retry (401 messaged distinctly, INV-4)
 *   empty   → "Create your first assistant" with a primary CTA
 *   success → the searchable/filterable card grid
 *
 * "Start chat" is the critical flow (AC-2): POST /chat/sessions with the
 * assistant_id, then open that session in the chat store and navigate to its conversation URL. A
 * 404/422 from create-session surfaces inline on the originating card (not a
 * crash — AC-5). Only a published assistant offers an enabled Start (the shared
 * `startAvailability` policy, #600); a 422 `assistant_not_published` means the
 * listed status went stale, so the library is reloaded to show the real one.
 */
import { useMemo, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { ApiError, createChatSession } from '@/api';
import type { Assistant, AssistantStatus } from '@/api';
import { useCurrentUser } from '@/features/auth';
import { useChatStore } from '@/features/chat/controls';
import { chatSessionPath } from '@/features/chat/launch';
import { ScrollArea } from '@/components/ScrollArea';
import { Icon, KpiCard } from '@/ui';
import { usePrincipalAbortScope } from '@/lib/usePrincipalAbortScope';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { assistantKeys, useAssistants, useMembers, useModels } from '../model/queries';
import { STATUS_LABEL } from '../model/presentation';
import { AssistantCard } from './AssistantCard';

type StatusFilter = 'all' | AssistantStatus;

const STATUS_FILTERS: ReadonlyArray<{ value: StatusFilter; label: string }> = [
  { value: 'all', label: 'All' },
  { value: 'published', label: STATUS_LABEL.published },
  { value: 'draft', label: STATUS_LABEL.draft },
  { value: 'disabled', label: STATUS_LABEL.disabled },
];

export function AssistantLibrary() {
  const query = useAssistants();
  const models = useModels();
  const members = useMembers();
  const me = useCurrentUser();
  const currentUserId = me.data?.id;
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const lifetime = usePrincipalAbortScope();

  const [search, setSearch] = useState('');
  const [status, setStatus] = useState<StatusFilter>('all');
  // Track which card started a chat + any per-card error, so only that card
  // shows its "Starting…" / inline failure.
  const [startingId, setStartingId] = useState<string | null>(null);
  const [startError, setStartError] = useState<{ id: string; message: string } | null>(null);

  const startChat = useMutation<
    { id: string },
    unknown,
    { assistant: Assistant; signal: AbortSignal }
  >({
    networkMode: 'always',
    mutationFn: async ({ assistant, signal }) => {
      signal.throwIfAborted();
      const session = await createChatSession({ assistant_id: assistant.id }, signal);
      signal.throwIfAborted();
      return session;
    },
  });

  const data = query.data?.items;
  const items = useMemo(() => data ?? [], [data]);
  const filtered = useMemo(() => filterAssistants(items, search, status), [items, search, status]);
  const summary = useMemo(() => {
    let published = 0;
    let drafts = 0;
    let featured = 0;
    for (const a of items) {
      if (a.status === 'published') published += 1;
      else if (a.status === 'draft') drafts += 1;
      if (a.featured) featured += 1;
    }
    return { total: items.length, published, drafts, featured };
  }, [items]);

  const handleStart = (assistant: Assistant) => {
    const signal = lifetime.current?.signal;
    if (!signal || signal.aborted) return;
    setStartingId(assistant.id);
    setStartError(null);
    startChat.mutate(
      { assistant, signal },
      {
        onSuccess: (session) => {
          if (signal.aborted) return;
          // Bind the chat workspace to the new session, then navigate to it. The
          // knowledge scope is NOT seeded from the assistant's (mutable) head
          // (#581): the chat view hydrates it from the session response, which
          // carries the PINNED version's effective scope.
          useChatStore.getState().openSession(session.id);
          navigate(chatSessionPath(session.id));
        },
        onError: (error) => {
          if (signal.aborted) return;
          setStartError({
            id: assistant.id,
            message: startChatErrorMessage(error),
          });
          // Stale status (#600): the card said published but the server no longer
          // agrees — reload the library so the card shows the real status + reason.
          if (error instanceof ApiError && error.problem?.code === 'assistant_not_published') {
            void queryClient.invalidateQueries({ queryKey: assistantKeys.list() });
          }
        },
        onSettled: () => {
          if (!signal.aborted) setStartingId(null);
        },
      },
    );
  };

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="lc-page-header">
        <div className="lc-page-header__inner">
          <div className="min-w-0">
            <span className="lc-page-header__eyebrow">
              <Icon name="sparkles" aria-hidden="true" />
              AI Workforce
            </span>
            <h1 className="lc-page-header__title">Assistants</h1>
            <p className="lc-page-header__sub">
              Saved, governed chat configurations — pick one to start a grounded chat, or build your
              own.
            </p>
          </div>
          <div className="lc-page-header__actions">
            <Link to="/assistants/skills" className="lc-btn-secondary">
              Built-in skills
            </Link>
            <Link
              to="/assistants/describe"
              className="lc-btn-secondary border-[var(--accent-line)] text-[var(--accent-strong)]"
            >
              <Icon name="sparkles" className="shrink-0" />
              Describe your assistant
            </Link>
            <Link to="/assistants/new" className="lc-btn-primary">
              <Icon name="plus" className="shrink-0" />
              New assistant
            </Link>
          </div>
        </div>
      </header>

      <div className="min-h-0 flex-1">
        <ScrollArea viewportClassName="px-6 py-6">
          <div className="mx-auto max-w-7xl space-y-5">
            {/* Summary KPIs + search/filter — only meaningful once there are assistants. */}
            {query.isSuccess && items.length > 0 ? (
              <>
                <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
                  <KpiCard label="Total assistants" value={summary.total} />
                  <KpiCard
                    label="Published"
                    value={summary.published}
                    delta={`${Math.round((summary.published / summary.total) * 100)}% ready`}
                    trend={summary.published > 0 ? 'up' : 'flat'}
                  />
                  <KpiCard
                    label="Drafts"
                    value={summary.drafts}
                    delta={summary.drafts > 0 ? 'Pending publish' : 'None waiting'}
                  />
                  <KpiCard
                    label="Featured"
                    value={summary.featured}
                    delta={summary.featured > 0 ? 'Library picks' : 'Not pinned yet'}
                  />
                </div>

                <div className="lc-surface-card flex flex-wrap items-center gap-3 p-3.5">
                  <label className="relative min-w-[14rem] flex-1">
                    <span className="sr-only">Search assistants</span>
                    <Icon
                      name="search"
                      className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-foreground-muted"
                    />
                    <input
                      type="search"
                      value={search}
                      onChange={(e) => setSearch(e.target.value)}
                      placeholder="Search by name, description, or owner"
                      className="w-full rounded-lg border border-border bg-[var(--surface-2)] py-2 pl-9 pr-3 text-sm outline-none transition-colors focus:bg-surface focus-visible:ring-2 focus-visible:ring-accent"
                    />
                  </label>
                  <div
                    className="inline-flex flex-wrap items-center gap-1 rounded-lg border border-border bg-[var(--surface-3)] p-1"
                    role="group"
                    aria-label="Filter by status"
                  >
                    {STATUS_FILTERS.map((f) => (
                      <button
                        key={f.value}
                        type="button"
                        aria-pressed={status === f.value}
                        onClick={() => setStatus(f.value)}
                        className={
                          status === f.value
                            ? 'rounded-md bg-accent px-3 py-1 text-xs font-semibold text-[var(--accent-contrast)] shadow-sm transition-colors'
                            : 'rounded-md px-3 py-1 text-xs font-medium text-foreground-muted transition-colors hover:text-foreground'
                        }
                      >
                        {f.label}
                      </button>
                    ))}
                  </div>
                </div>
              </>
            ) : null}

            <Body
              query={query}
              items={items}
              filtered={filtered}
              models={models.data?.items}
              members={members.data?.items}
              currentUserId={currentUserId}
              startingId={startingId}
              startError={startError}
              onStart={handleStart}
              onClearFilters={() => {
                setSearch('');
                setStatus('all');
              }}
            />
          </div>
        </ScrollArea>
      </div>
    </div>
  );
}

type AssistantsQuery = ReturnType<typeof useAssistants>;

/**
 * A user-facing message for a failed "Start chat". The lead is always the same
 * friendly guidance (a raw problem `title` like "Not Found" isn't actionable);
 * a server-supplied `detail` (e.g. "assistant is not published") is appended when
 * present so the user learns why.
 */
function startChatErrorMessage(error: unknown): string {
  const base = 'Could not start a chat with this assistant.';
  if (error instanceof ApiError && error.problem?.detail) {
    return `${base} ${error.problem.detail}`;
  }
  return base;
}

function filterAssistants(items: Assistant[], search: string, status: StatusFilter): Assistant[] {
  const q = search.trim().toLowerCase();
  return items.filter((a) => {
    if (status !== 'all' && a.status !== status) return false;
    if (q === '') return true;
    const haystack = `${a.name} ${a.description ?? ''} ${a.owner}`.toLowerCase();
    return haystack.includes(q);
  });
}

function Body({
  query,
  items,
  filtered,
  models,
  members,
  currentUserId,
  startingId,
  startError,
  onStart,
  onClearFilters,
}: {
  query: AssistantsQuery;
  items: Assistant[];
  filtered: Assistant[];
  models: Parameters<typeof AssistantCard>[0]['models'];
  members: Parameters<typeof AssistantCard>[0]['members'];
  currentUserId?: string;
  startingId: string | null;
  startError: { id: string; message: string } | null;
  onStart: (assistant: Assistant) => void;
  onClearFilters: () => void;
}) {
  if (query.isPending) return <LoadingGrid />;
  if (query.isError) {
    return (
      <ErrorState
        error={query.error}
        onRetry={() => void query.refetch()}
        busy={query.isFetching}
      />
    );
  }
  if (items.length === 0) return <EmptyState />;
  if (filtered.length === 0) return <NoMatches onClear={onClearFilters} />;

  return (
    <ul aria-label="Assistants" className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-3">
      {filtered.map((assistant) => (
        <li key={assistant.id} className="min-w-0">
          <AssistantCard
            assistant={assistant}
            models={models}
            members={members}
            currentUserId={currentUserId}
            starting={startingId === assistant.id}
            startError={startError?.id === assistant.id ? startError.message : null}
            onStart={onStart}
          />
        </li>
      ))}
    </ul>
  );
}

function LoadingGrid() {
  return (
    <div
      role="status"
      aria-busy="true"
      aria-live="polite"
      className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-3"
    >
      <span className="sr-only">Loading assistants…</span>
      {[0, 1, 2, 3, 4, 5].map((i) => (
        <div key={i} className="lc-surface-card h-56 p-5" aria-hidden="true">
          <div className="flex gap-3">
            <div className="lc-skeleton" style={{ width: 40, height: 40, borderRadius: 10 }} />
            <div className="grow space-y-2">
              <div className="lc-skeleton" style={{ width: '55%' }} />
              <div className="lc-skeleton" style={{ width: '80%' }} />
            </div>
          </div>
          <div className="lc-skeleton" style={{ width: '100%', marginTop: 24, height: 48 }} />
          <div className="lc-skeleton" style={{ width: '65%', marginTop: 18, height: 34 }} />
        </div>
      ))}
    </div>
  );
}

function EmptyState() {
  return (
    <div className="mx-auto max-w-4xl py-2">
      <div className="lc-empty-hero">
        <span className="lc-empty-hero__icon" aria-hidden="true">
          <Icon name="sparkles" />
        </span>
        <div>
          <h2 className="lc-empty-hero__title">Create your first assistant</h2>
          <p className="lc-empty-hero__body">
            Give it plain-language instructions, pick a model and the sources it can read, and share
            it with your team — no code required.
          </p>
        </div>
        <div className="lc-empty-hero__actions">
          <Link to="/assistants/describe" className="lc-btn-primary">
            <Icon name="sparkles" className="shrink-0" />
            Describe your assistant
          </Link>
          <Link to="/assistants/new" className="lc-btn-secondary">
            <Icon name="plus" className="shrink-0" />
            Start from a blank form
          </Link>
        </div>
        <div className="lc-empty-hero__grid" aria-label="Starter blueprints">
          <div className="lc-empty-hero__tile">
            <div className="lc-empty-hero__tile-head">
              <Icon name="message-square" aria-hidden="true" />
              <span>Knowledge Q&amp;A</span>
            </div>
            <p>
              Answer policy and handbook questions with verified inline citations scoped to approved
              team spaces.
            </p>
          </div>
          <div className="lc-empty-hero__tile">
            <div className="lc-empty-hero__tile-head">
              <Icon name="file-text" aria-hidden="true" />
              <span>Document Analyst</span>
            </div>
            <p>
              Compare contracts, extract key terms, and synthesize lengthy reports across connected
              repositories.
            </p>
          </div>
          <div className="lc-empty-hero__tile">
            <div className="lc-empty-hero__tile-head">
              <Icon name="calendar" aria-hidden="true" />
              <span>Scheduled Digest</span>
            </div>
            <p>
              Pair an assistant with a recurring schedule to deliver cited status briefings straight
              to your run inbox.
            </p>
          </div>
        </div>
      </div>
    </div>
  );
}

function NoMatches({ onClear }: { onClear: () => void }) {
  return (
    <div className="lc-surface-card mx-auto flex max-w-xl flex-col items-center gap-3 px-6 py-14 text-center">
      <span
        aria-hidden="true"
        className="grid h-11 w-11 place-items-center rounded-xl border border-border bg-[var(--surface-2)] text-foreground-muted"
      >
        <Icon name="search" />
      </span>
      <div>
        <p className="text-sm font-medium">No assistants match your search or filter.</p>
        <p className="mt-1 text-xs text-foreground-muted">
          Try a different keyword or reset the status filter.
        </p>
      </div>
      <button type="button" onClick={onClear} className="lc-btn-secondary">
        Clear filters
      </button>
    </div>
  );
}

function ErrorState({
  error,
  onRetry,
  busy,
}: {
  error: unknown;
  onRetry: () => void;
  busy: boolean;
}) {
  // A 401 (expired/missing token, INV-4) is a re-auth dead-end a retry won't fix;
  // message it honestly. Everything else is transient — offer a retry.
  const status = error instanceof ApiError ? error.status : 0;
  const unauthorized = status === 401;
  const message = unauthorized
    ? 'Your session expired. Sign in again to see your assistants.'
    : error instanceof ApiError
      ? error.displayMessage || 'Could not load your assistants.'
      : 'Could not load your assistants.';

  return (
    <div
      role="alert"
      className="mx-auto flex max-w-2xl flex-col items-center gap-3 rounded-xl border border-danger/40 bg-danger/10 p-8 text-center shadow-sm"
    >
      <Icon name="alert-triangle" aria-hidden="true" className="text-danger" />
      <p className="text-sm font-semibold text-danger">Couldn’t load assistants</p>
      <p className="max-w-sm text-sm text-foreground-muted">{message}</p>
      {!unauthorized ? (
        <button type="button" onClick={onRetry} disabled={busy} className="lc-btn-secondary">
          {busy ? 'Retrying…' : 'Retry'}
        </button>
      ) : null}
    </div>
  );
}
