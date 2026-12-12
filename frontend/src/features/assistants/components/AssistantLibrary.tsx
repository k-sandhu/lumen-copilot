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
import { Icon } from '@/ui';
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
              <Icon name="sparkles" className="shrink-0" aria-hidden="true" />
              Describe your assistant
            </Link>
            <Link to="/assistants/new" className="lc-btn-primary">
              <Icon name="plus" className="shrink-0" aria-hidden="true" />
              New assistant
            </Link>
          </div>
        </div>
      </header>

      <div className="min-h-0 flex-1">
        <ScrollArea viewportClassName="px-6 py-5">
          <div className="mx-auto max-w-7xl space-y-4">
            {/* Compact operational summary + search/filter — only meaningful once there are assistants. */}
            {query.isSuccess && items.length > 0 ? (
              <div className="flex flex-col gap-3">
                <dl
                  aria-label="Assistant counts"
                  className="flex flex-wrap items-center gap-x-5 gap-y-1.5 border-b border-border pb-3 text-xs text-foreground-muted tabular-nums"
                >
                  <div className="flex items-baseline gap-1.5">
                    <dt>Total</dt>
                    <dd className="font-semibold text-foreground">{summary.total}</dd>
                  </div>
                  <div className="flex items-baseline gap-1.5">
                    <dt>Published</dt>
                    <dd className="font-semibold text-foreground">{summary.published}</dd>
                  </div>
                  <div className="flex items-baseline gap-1.5">
                    <dt>Drafts</dt>
                    <dd className="font-semibold text-foreground">{summary.drafts}</dd>
                  </div>
                  <div className="flex items-baseline gap-1.5">
                    <dt>Featured</dt>
                    <dd className="font-semibold text-foreground">{summary.featured}</dd>
                  </div>
                </dl>

                <div className="flex flex-wrap items-center gap-3">
                  <label className="relative min-w-[14rem] flex-1">
                    <span className="sr-only">Search assistants</span>
                    <Icon
                      name="search"
                      aria-hidden="true"
                      className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-foreground-muted"
                    />
                    <input
                      type="search"
                      name="assistant-search"
                      autoComplete="off"
                      value={search}
                      onChange={(e) => setSearch(e.target.value)}
                      placeholder="Search by name, description, or owner…"
                      className="w-full rounded-lg border border-border bg-surface py-2 pl-9 pr-3 text-sm text-foreground outline-none transition-[border-color,background-color] duration-150 focus-visible:border-accent focus-visible:ring-2 focus-visible:ring-accent"
                    />
                  </label>
                  <div
                    className="inline-flex flex-wrap items-center gap-1 rounded-lg border border-border bg-[var(--surface-2)] p-1"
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
                            ? 'rounded-md bg-accent px-3 py-1 text-xs font-semibold text-[var(--accent-contrast)] transition-colors duration-150'
                            : 'rounded-md px-3 py-1 text-xs font-medium text-foreground-muted transition-colors duration-150 hover:text-foreground'
                        }
                      >
                        {f.label}
                      </button>
                    ))}
                  </div>
                </div>
              </div>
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
        <div key={i} className="lc-surface-card space-y-3 p-5" aria-hidden="true">
          <div className="lc-skeleton" style={{ width: '58%', height: 18 }} />
          <div className="lc-skeleton" style={{ width: '34%', height: 14 }} />
          <div className="lc-skeleton" style={{ width: '92%', height: 34 }} />
          <div className="lc-skeleton" style={{ width: '75%', height: 14 }} />
          <div className="lc-skeleton" style={{ width: '65%', marginTop: 12, height: 32 }} />
        </div>
      ))}
    </div>
  );
}

function EmptyState() {
  return (
    <div className="mx-auto max-w-2xl py-4">
      <div className="lc-empty-state">
        <span className="lc-empty-state__icon" aria-hidden="true">
          <Icon name="sparkles" />
        </span>
        <div>
          <h2 className="lc-empty-state__title">Create your first assistant</h2>
          <p className="lc-empty-state__body">
            Give it plain-language instructions, choose a model and approved sources, and share it
            with your team.
          </p>
        </div>
        <div className="lc-empty-state__actions">
          <Link to="/assistants/describe" className="lc-btn-primary">
            <Icon name="sparkles" className="shrink-0" aria-hidden="true" />
            Describe your assistant
          </Link>
          <Link to="/assistants/new" className="lc-btn-secondary">
            <Icon name="plus" className="shrink-0" aria-hidden="true" />
            Start from a blank form
          </Link>
        </div>
      </div>
    </div>
  );
}

function NoMatches({ onClear }: { onClear: () => void }) {
  return (
    <div className="mx-auto max-w-xl py-4">
      <div className="lc-empty-state">
        <span aria-hidden="true" className="lc-empty-state__icon">
          <Icon name="search" />
        </span>
        <div>
          <p className="lc-empty-state__title">No assistants match your search or filter.</p>
          <p className="lc-empty-state__body">
            Try a different keyword or reset the status filter.
          </p>
        </div>
        <div className="lc-empty-state__actions">
          <button type="button" onClick={onClear} className="lc-btn-secondary">
            Clear filters
          </button>
        </div>
      </div>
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
      className="mx-auto flex max-w-2xl flex-col items-center gap-3 rounded-xl border border-danger/40 bg-danger/10 p-8 text-center"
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
