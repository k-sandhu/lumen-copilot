/**
 * SourcesPanel (#27, ADR-0009; #455, ADR-0019) — the Sources screen body: the
 * connector grid plus the add / re-sync / remove flows, to the wireframe
 * (docs/wireframes/sources.html), extended for managed connectors: the Google
 * Drive add flow (config → `connect` → consent redirect), the OAuth
 * return-state banner (`?connect=ok|error`, the frozen callback contract), the
 * per-source health surface, and the Connect / Reauthorize actions.
 *
 * Implements EVERY async state (frontend/AGENTS.md "every state, not just
 * success"):
 *   loading → a KPI + card skeleton grid
 *   error   → an actionable message with retry (401 messaged distinctly, INV-4)
 *   empty   → "Add your first source — paste a link" with a primary CTA
 *   success → KPI summary + the connector grid + the dashed "add" tile
 *
 * ADMIN GATING (INV-5): managed-connector affordances (gdrive add / connect /
 * reauthorize) exist ONLY for tenant admins — derived from the /auth/me roles.
 * A direct 403 (e.g. a role revoked server-side mid-session) surfaces as an
 * inline error on the card, never a blank pane (the #160 lesson).
 *
 * Mutations live in the model hooks; this composes them and tracks which source
 * a per-source action targets so only that card shows its in-flight state. The
 * grid scrolls independently inside a min-h-0 column so many sources / long
 * URLs never force a whole-page scroll.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { ApiError } from '@/api';
import { ScrollArea } from '@/components/ScrollArea';
import { Icon, KpiCard } from '@/ui';
import { useCurrentUser } from '@/features/auth';
import { useConnectSource, useDeleteSource, useSources, useSyncSource } from '../model/queries';
import {
  connectReturnErrorMessage,
  connectSourceErrorMessage,
  deleteSourceErrorMessage,
  isGdriveSource,
  relativeTime,
  sourceDetail,
  sourceName,
} from '../model/presentation';
import { navigateToConsent } from '../model/browser';
import { useConnectReturn } from '../model/useConnectReturn';
import type { useLiveDatabaseSources } from '../model/useLiveDatabaseSources';
import type { Source } from '../model/types';
import { SourceCard } from './SourceCard';
import { LiveDatabaseCard } from './LiveDatabaseCard';
import { AddSourceModal } from './AddSourceModal';
import { ConfirmDialog } from '@/components/ConfirmDialog';

interface SourcesPanelProps {
  live?: ReturnType<typeof useLiveDatabaseSources>;
  onRegisterPostgres?: () => void;
  focusOnMount?: boolean;
}

export function SourcesPanel({
  live,
  onRegisterPostgres,
  focusOnMount = false,
}: SourcesPanelProps = {}) {
  const query = useSources();
  const sync = useSyncSource();
  const connect = useConnectSource();
  const remove = useDeleteSource();
  const currentUser = useCurrentUser();
  const connectReturn = useConnectReturn();
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (!focusOnMount) return;
    const frame = requestAnimationFrame(() => heading.current?.focus({ preventScroll: true }));
    return () => cancelAnimationFrame(frame);
  }, [focusOnMount]);

  // Managed-connector affordances are tenant-admin only (ADR-0019 §1, INV-5).
  const isAdmin =
    Array.isArray(currentUser.data?.roles) && currentUser.data.roles.includes('admin');

  const [addOpen, setAddOpen] = useState(false);
  // Stable so the modal's focus trap doesn't re-fire (and steal focus from a
  // field mid-typing) every time this panel re-renders, e.g. on the sync poll.
  const closeAdd = useCallback(() => setAddOpen(false), []);
  // The source pending removal confirmation (null = dialog closed).
  const [pendingRemove, setPendingRemove] = useState<Source | null>(null);
  // The mapped failure of the LAST confirmed remove — rendered inside the
  // confirm dialog (a 403 from the action-time admin gate must be visible,
  // never silently discarded).
  const [removeError, setRemoveError] = useState<string | null>(null);
  // Track the id each mutation targets so only that card shows its busy state.
  const [syncingId, setSyncingId] = useState<string | null>(null);
  const [syncError, setSyncError] = useState<{ id: string; error: ApiError } | null>(null);
  const [connectingId, setConnectingId] = useState<string | null>(null);
  const [connectError, setConnectError] = useState<{ id: string; error: ApiError } | null>(null);

  const items = query.data?.items ?? [];

  const handleSync = (source: Source) => {
    setSyncingId(source.id);
    setSyncError(null);
    sync.mutate(source.id, {
      onError: (error) =>
        setSyncError({
          id: source.id,
          error: error instanceof ApiError ? error : new ApiError('Sync failed', 0),
        }),
      onSuccess: () => setSyncError(null),
      onSettled: () => setSyncingId(null),
    });
  };

  // Start (or restart) the consent flow for a managed source (Connect /
  // Reauthorize). On success the BROWSER leaves for the provider's consent
  // screen; it returns via the callback's 302 with the connect query params.
  const handleConnect = (source: Source) => {
    setConnectingId(source.id);
    setConnectError(null);
    connect.mutate(source.id, {
      onSuccess: (res) => navigateToConsent(res.authorization_url),
      onError: (error) => {
        const apiError =
          error instanceof ApiError ? error : new ApiError('Could not start the consent flow', 0);
        // Surface the mapped human message on the card (403 → the admin gate,
        // INV-5) — an error state, never a blank pane. The problem body is
        // deliberately dropped so displayMessage renders OUR mapping.
        setConnectError({
          id: source.id,
          error: new ApiError(connectSourceErrorMessage(apiError), apiError.status),
        });
      },
      onSettled: () => setConnectingId(null),
    });
  };

  // Close the confirm on SUCCESS only. On error the dialog stays open with the
  // mapped message (403 = the admin gate re-checked at action time, INV-5) and
  // Cancel remains available — the pane never wedges or goes blank.
  const confirmRemove = () => {
    if (!pendingRemove) return;
    const id = pendingRemove.id;
    setRemoveError(null);
    remove.mutate(id, {
      onSuccess: () => {
        setRemoveError(null);
        setPendingRemove(null);
      },
      onError: (error) =>
        setRemoveError(
          deleteSourceErrorMessage(
            error instanceof ApiError ? error : new ApiError('Remove failed', 0),
          ),
        ),
    });
  };

  const requestRemove = (source: Source) => {
    setRemoveError(null);
    setPendingRemove(source);
  };

  const cancelRemove = () => {
    setRemoveError(null);
    setPendingRemove(null);
  };

  return (
    <div className="flex h-full min-h-0 flex-col">
      {/* Header */}
      <header className="lc-page-header">
        <div className="lc-page-header__inner">
          <div className="min-w-0">
            <span className="lc-page-header__eyebrow">Integrations</span>
            <h1
              ref={heading}
              tabIndex={focusOnMount ? -1 : undefined}
              className="lc-page-header__title"
            >
              Sources
            </h1>
            <p className="lc-page-header__sub">
              Connected systems Lumen reads from. Synced documents appear in Spaces with source
              permissions applied.
            </p>
          </div>
          <div className="lc-page-header__actions">
            {onRegisterPostgres && (
              <Link to="/sources?postgresql=manage" className="lc-btn-secondary">
                <Icon name="database" /> Manage PostgreSQL
              </Link>
            )}
            <button type="button" onClick={() => setAddOpen(true)} className="lc-btn-primary">
              <Icon name="plug" className="shrink-0" />
              Add source
            </button>
          </div>
        </div>
      </header>

      {/* OAuth consent return banner (the frozen ?connect=ok|error contract) */}
      {connectReturn.result ? (
        <ConnectReturnBanner result={connectReturn.result} onDismiss={connectReturn.dismiss} />
      ) : null}

      <div className="min-h-0 flex-1">
        <ScrollArea viewportClassName="px-6 py-6">
          <Body
            query={query}
            live={live}
            items={items}
            isAdmin={isAdmin}
            syncingId={syncingId}
            syncError={syncError}
            connectingId={connectingId}
            connectError={connectError}
            removingId={remove.isPending ? (pendingRemove?.id ?? null) : null}
            onAdd={() => setAddOpen(true)}
            onSync={handleSync}
            onConnect={handleConnect}
            onRemove={requestRemove}
          />
        </ScrollArea>
      </div>

      <AddSourceModal
        open={addOpen}
        onClose={closeAdd}
        isAdmin={isAdmin}
        onPostgres={
          onRegisterPostgres &&
          (() => {
            closeAdd();
            onRegisterPostgres();
          })
        }
      />
      <ConfirmDialog
        open={pendingRemove !== null}
        title="Remove this source?"
        description={
          pendingRemove
            ? `Removing ${sourceName(pendingRemove)} (${sourceDetail(pendingRemove)}) deletes the ${pendingRemove.indexed_count.toLocaleString()} document${pendingRemove.indexed_count === 1 ? '' : 's'} it ingested. This can't be undone.`
            : ''
        }
        confirmLabel="Remove source"
        busy={remove.isPending}
        error={removeError}
        onConfirm={confirmRemove}
        onCancel={cancelRemove}
      />
    </div>
  );
}

/** The success / error banner for an OAuth consent round-trip return. */
function ConnectReturnBanner({
  result,
  onDismiss,
}: {
  result: NonNullable<ReturnType<typeof useConnectReturn>['result']>;
  onDismiss: () => void;
}) {
  const ok = result.kind === 'ok';
  return (
    <div
      role={ok ? 'status' : 'alert'}
      className={
        ok
          ? 'flex shrink-0 items-start gap-2 border-b border-ok/40 bg-ok/10 px-5 py-2.5 text-sm text-foreground'
          : 'flex shrink-0 items-start gap-2 border-b border-danger/40 bg-danger/10 px-5 py-2.5 text-sm text-foreground'
      }
    >
      <Icon name={ok ? 'check' : 'alert-triangle'} className="mt-0.5 shrink-0" />
      <p className="min-w-0 grow">
        {ok
          ? 'Google Drive connected — the first sync has started.'
          : connectReturnErrorMessage(result.kind === 'error' ? result.reason : null)}
      </p>
      <button
        type="button"
        onClick={onDismiss}
        aria-label="Dismiss"
        className="shrink-0 rounded-md border border-border p-1 text-foreground-muted hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
      >
        <Icon name="x" />
      </button>
    </div>
  );
}

type SourcesQuery = ReturnType<typeof useSources>;

function Body({
  query,
  live,
  items,
  isAdmin,
  syncingId,
  syncError,
  connectingId,
  connectError,
  removingId,
  onAdd,
  onSync,
  onConnect,
  onRemove,
}: {
  query: SourcesQuery;
  live?: SourcesPanelProps['live'];
  items: Source[];
  isAdmin: boolean;
  syncingId: string | null;
  syncError: { id: string; error: ApiError } | null;
  connectingId: string | null;
  connectError: { id: string; error: ApiError } | null;
  removingId: string | null;
  onAdd: () => void;
  onSync: (source: Source) => void;
  onConnect: (source: Source) => void;
  onRemove: (source: Source) => void;
}) {
  const documentCards = query.isSuccess ? items : [];
  const databaseCards =
    live?.isSuccess && live.isFetchedAfterMount && !live.isFetching ? live.data.sources : [];
  const showGrid = documentCards.length > 0 || databaseCards.length > 0;
  const liveLoading = Boolean(live?.isFetching);

  return (
    <div className="space-y-5">
      {query.isPending && <LoadingGrid />}
      {query.isError && (
        <ErrorState
          error={query.error}
          onRetry={() => void query.refetch()}
          busy={query.isFetching}
        />
      )}
      {documentCards.length > 0 && <KpiRow items={documentCards} includesLive={Boolean(live)} />}
      {liveLoading && (
        <p role="status" className="text-sm text-foreground-muted">
          Checking live database access…
        </p>
      )}
      {live?.isError && !liveLoading && (
        <div
          role="alert"
          className="flex flex-wrap items-center gap-3 rounded-lg border border-border p-3 text-sm"
        >
          <p>Could not load live database sources.</p>
          <button
            type="button"
            onClick={() => void live.refetch()}
            className="min-h-10 rounded-md border border-border px-3 font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
          >
            Retry live sources
          </button>
        </div>
      )}
      {showGrid ? (
        <ul
          aria-label="Connected sources"
          className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-3"
        >
          {documentCards.map((source) => (
            <li key={source.id} className="min-w-0">
              <SourceCard
                source={source}
                isAdmin={isAdmin}
                syncing={syncingId === source.id}
                syncError={syncError?.id === source.id ? syncError.error : null}
                connecting={connectingId === source.id}
                connectError={connectError?.id === source.id ? connectError.error : null}
                removing={removingId === source.id}
                onSync={onSync}
                onConnect={onConnect}
                onRemove={onRemove}
              />
            </li>
          ))}
          {databaseCards.map((source) => (
            <li key={`postgresql:${source.connection}`} className="min-w-0">
              <LiveDatabaseCard source={source} />
            </li>
          ))}
          <li className="min-w-0">
            <AddTile onAdd={onAdd} />
          </li>
        </ul>
      ) : query.isSuccess && !liveLoading && !live?.isError ? (
        <EmptyState onAdd={onAdd} isAdmin={isAdmin} />
      ) : null}
    </div>
  );
}

function KpiRow({ items, includesLive }: { items: Source[]; includesLive: boolean }) {
  const { connected, indexed, attention, lastSynced } = useMemo(() => summarize(items), [items]);
  return (
    <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
      <KpiCard
        label={includesLive ? 'Document sources' : 'Connected sources'}
        value={connected.toLocaleString()}
      />
      <KpiCard label="Objects indexed" value={indexed.toLocaleString()} />
      <KpiCard
        label="Needs attention"
        value={attention.toLocaleString()}
        delta={
          attention === 0
            ? 'all healthy'
            : `${attention} ${attention === 1 ? 'needs' : 'need'} attention`
        }
        trend={attention === 0 ? 'flat' : 'down'}
      />
      <KpiCard label="Last sync" value={lastSynced ?? '—'} />
    </div>
  );
}

function summarize(items: Source[]): {
  connected: number;
  indexed: number;
  attention: number;
  lastSynced: string | null;
} {
  let indexed = 0;
  let attention = 0;
  let latest = 0;
  for (const s of items) {
    indexed += s.indexed_count;
    // A failed sync, a dead OAuth grant, or an unconsented managed source all
    // need a human — count them in the attention KPI.
    if (
      s.status === 'error' ||
      s.status === 'pending_auth' ||
      (isGdriveSource(s) && s.reauthorize_required)
    ) {
      attention += 1;
    }
    const ts = s.last_synced_at ? Date.parse(s.last_synced_at) : NaN;
    if (!Number.isNaN(ts) && ts > latest) latest = ts;
  }
  return {
    connected: items.length,
    indexed,
    attention,
    lastSynced: latest > 0 ? relativeTime(new Date(latest).toISOString()) : null,
  };
}

function LoadingGrid() {
  return (
    <div role="status" aria-busy="true" aria-live="polite" className="space-y-5">
      <span className="sr-only">Loading connected sources…</span>
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        {[0, 1, 2, 3].map((i) => (
          <div key={i} className="lc-surface-card p-4" aria-hidden="true">
            <div className="lc-skeleton" style={{ width: '60%' }} />
            <div className="lc-skeleton" style={{ width: '40%', marginTop: 12, height: 24 }} />
          </div>
        ))}
      </div>
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-3">
        {[0, 1, 2, 3, 4, 5].map((i) => (
          <div key={i} className="lc-surface-card h-52 p-5" aria-hidden="true">
            <div className="flex gap-3">
              <div className="lc-skeleton" style={{ width: 42, height: 42, borderRadius: 10 }} />
              <div className="grow space-y-2">
                <div className="lc-skeleton" style={{ width: '50%' }} />
                <div className="lc-skeleton" style={{ width: '80%' }} />
              </div>
            </div>
            <div className="lc-skeleton" style={{ width: '100%', marginTop: 24, height: 36 }} />
          </div>
        ))}
      </div>
    </div>
  );
}

function EmptyState({ onAdd, isAdmin }: { onAdd: () => void; isAdmin: boolean }) {
  return (
    <div className="lc-empty-hero">
      <span className="lc-empty-hero__icon" aria-hidden="true">
        <Icon name="plug" />
      </span>
      <div>
        <h2 className="lc-empty-hero__title">Add your first source — paste a link</h2>
        <p className="lc-empty-hero__body">
          Connect a web page, an RSS/Atom feed, or a sitemap and Lumen will ingest it so you can
          chat over it. Zero setup — just a URL.
          {isAdmin
            ? ' As a tenant admin you can also connect Google Drive — its file permissions are mirrored, never widened.'
            : ''}
        </p>
      </div>
      <div className="lc-empty-hero__actions">
        <button type="button" onClick={onAdd} className="lc-btn-primary">
          <Icon name="plug" className="shrink-0" />
          Add source
        </button>
      </div>
      <div
        className={
          isAdmin ? 'lc-empty-hero__grid !max-w-3xl sm:!grid-cols-2' : 'lc-empty-hero__grid'
        }
      >
        <div className="lc-empty-hero__tile">
          <div className="lc-empty-hero__tile-head">
            <Icon name="globe" />
            <span>Web pages</span>
          </div>
          <p>Crawl and index documentation pages, runbooks, and public references from any URL.</p>
        </div>
        <div className="lc-empty-hero__tile">
          <div className="lc-empty-hero__tile-head">
            <Icon name="bell" />
            <span>RSS &amp; Atom feeds</span>
          </div>
          <p>Stay synced automatically as changelogs, release notes, and team updates publish.</p>
        </div>
        <div className="lc-empty-hero__tile">
          <div className="lc-empty-hero__tile-head">
            <Icon name="list" />
            <span>Sitemaps</span>
          </div>
          <p>Bulk index entire documentation sites and handbooks from a single sitemap URL.</p>
        </div>
        {isAdmin ? (
          <div className="lc-empty-hero__tile">
            <div className="lc-empty-hero__tile-head">
              <Icon name="shield-check" />
              <span>Google Drive</span>
            </div>
            <p>
              Mirror workspace files and folders with source permissions enforced at retrieval time.
            </p>
          </div>
        ) : null}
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
    ? 'Your session expired. Sign in again to manage your sources.'
    : error instanceof ApiError
      ? error.displayMessage || 'Could not load your sources.'
      : 'Could not load your sources.';

  return (
    <div
      role="alert"
      className="flex flex-col items-center gap-3 rounded-xl border border-danger/40 bg-danger/10 p-8 text-center"
    >
      <Icon name="alert-triangle" aria-hidden="true" />
      <p className="text-sm font-medium text-danger">Couldn’t load sources</p>
      <p className="max-w-sm text-sm text-foreground-muted">{message}</p>
      {!unauthorized ? (
        <button
          type="button"
          onClick={onRetry}
          disabled={busy}
          className="rounded-md border border-border bg-surface px-3 py-1.5 text-sm hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-60"
        >
          {busy ? 'Retrying…' : 'Retry'}
        </button>
      ) : null}
    </div>
  );
}

function AddTile({ onAdd }: { onAdd: () => void }) {
  return (
    <button
      type="button"
      onClick={onAdd}
      className="group flex h-full min-h-[13rem] w-full flex-col items-center justify-center gap-2.5 rounded-[var(--r-lg)] border border-dashed border-[var(--border-strong)] bg-surface/70 p-5 text-sm font-medium text-foreground-muted transition-colors hover:border-accent/60 hover:bg-surface hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
    >
      <span
        aria-hidden="true"
        className="grid h-10 w-10 place-items-center rounded-xl border border-border bg-surface-muted text-foreground-muted transition-colors group-hover:border-[var(--accent-line)] group-hover:bg-[var(--accent-weak)] group-hover:text-[var(--accent-strong)]"
      >
        <Icon name="plus" />
      </span>
      <span>Add a source</span>
    </button>
  );
}
