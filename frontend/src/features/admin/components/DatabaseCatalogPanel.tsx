import { useEffect, useRef, useState } from 'react';
import {
  changeCatalogSourceState,
  registerCatalogSource,
  updateCatalogSource,
  type CatalogSource,
} from '@/api/adminDatabaseCatalog';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { usePrincipalScopeKey } from '@/lib/usePrincipalScopeKey';
import { Icon, StatusDot } from '@/ui';
import { ADMIN_PANEL_CAPABILITIES } from '../model/panelCapabilities';
import { useDatabaseCatalogAdmin } from '../model/useDatabaseCatalogAdmin';
import { DatabaseConnectionForm } from './DatabaseConnectionForm';
import { DatabaseViewEditor } from './DatabaseViewEditor';
import { PanelCapabilityBadge } from './PanelState';
import './databaseCatalog.css';

const status = {
  ready: { label: 'Ready', tone: 'muted' },
  validated: { label: 'Validated', tone: 'ok' },
  drifted: { label: 'Schema drift', tone: 'warn' },
  disabled: { label: 'Disabled', tone: 'muted' },
} as const;

function Health({ source }: { source: CatalogSource }) {
  const state = status[source.state];
  return <StatusDot tone={state.tone} label={state.label} className="lc-db-admin-health" />;
}

function Availability({ source }: { source: CatalogSource }) {
  if (source.state === 'disabled') return <p>Queries disabled</p>;
  if (source.state === 'drifted') return <p>Validate again to check the approved schema.</p>;
  if (source.state === 'ready') return <p>Validate this connection before curating its views.</p>;
  return source.query_available ? (
    <p>Available to readers with current grants</p>
  ) : (
    <p>Waiting for operator activation</p>
  );
}

export function DatabaseCatalogPanel({
  startRegistration = false,
}: { startRegistration?: boolean } = {}) {
  const account = usePrincipalScopeKey();
  return <AccountCatalog key={account} startRegistration={startRegistration} />;
}

function AccountCatalog({ startRegistration }: { startRegistration: boolean }) {
  const catalog = useDatabaseCatalogAdmin();
  const [editing, setEditing] = useState<'registration' | 'connection' | undefined>(
    startRegistration ? 'registration' : undefined,
  );
  const [confirmation, setConfirmation] = useState(false);
  const register = useRef<HTMLButtonElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const detail = catalog.detail;
  const source = detail?.source;
  const writing = catalog.busy === 'writing';
  const locked = Boolean(catalog.busy || catalog.conflict);

  useEffect(() => {
    if (source && !editing && !confirmation) heading.current?.focus();
  }, [confirmation, editing, source]);

  useEffect(() => {
    if (!source && editing === 'connection') setEditing(undefined);
    if (!source) setConfirmation(false);
  }, [editing, source]);

  if (catalog.denied) {
    return <p role="alert">You no longer have access to manage database sources.</p>;
  }

  function setState(next: 'validate' | 'disable') {
    if (!source) return;
    void catalog
      .mutate(
        (signal) => changeCatalogSourceState(source.id, next, source.revision, signal),
        next === 'validate' ? 'Connection validated.' : 'Database source disabled.',
        next === 'validate'
          ? 'Validation did not complete. Check the approved connection with your operator and try again.'
          : 'Could not disable this source. Try again.',
        true,
      )
      .then(() => {
        if (next === 'disable') setConfirmation(false);
      });
  }

  return (
    <section className="lc-db-admin" aria-label="Database catalog">
      <header className="lc-db-admin-header">
        <div className="lc-db-admin-title">
          <span className="lc-db-admin-icon">
            <Icon name="database" />
          </span>
          <div>
            <div className="flex flex-wrap items-center gap-2">
              <h2>Database sources</h2>
              <PanelCapabilityBadge capability={ADMIN_PANEL_CAPABILITIES['database-sources']} />
            </div>
            <p>
              Register, validate, or disable approved PostgreSQL connections and curate the views
              people can query (audited changes).
            </p>
          </div>
        </div>
        <button
          ref={register}
          type="button"
          className="lc-db-admin-button lc-db-admin-button-primary"
          disabled={writing || Boolean(editing)}
          onClick={() => {
            catalog.clearSelection();
            setEditing('registration');
          }}
        >
          <Icon name="plus" /> Register source
        </button>
      </header>
      <div className="lc-db-admin-grid">
        <WorkspacePanel
          workspace="admin-database-catalog"
          panel="directory"
          label="database source directory"
          as="aside"
          className="lc-db-admin-card lc-db-admin-directory"
        >
          <div className="lc-db-admin-card-body">
            <div className="lc-db-admin-directory-header">
              <h3>Connections</h3>
              <button
                type="button"
                className="lc-db-admin-button"
                disabled={catalog.directoryLoading || writing}
                onClick={() => {
                  void catalog.loadDirectory();
                  if (source) void catalog.select(source.id, true);
                }}
              >
                Refresh sources
              </button>
            </div>
            {catalog.directoryLoading && <p role="status">Checking sources…</p>}
            {catalog.directoryError && (
              <p role="alert">Could not load sources. Refresh sources to try again.</p>
            )}
            {!catalog.directoryLoading && !catalog.directoryError && !catalog.page.items.length && (
              <p>No database sources are registered yet.</p>
            )}
            <ul className="lc-db-admin-sources">
              {catalog.page.items.map((entry) => (
                <li key={entry.id}>
                  <button
                    type="button"
                    disabled={writing || Boolean(editing)}
                    aria-pressed={entry.id === catalog.selected}
                    onClick={() => void catalog.select(entry.id)}
                  >
                    <strong>{entry.name}</strong>
                    <Health source={entry} />
                  </button>
                </li>
              ))}
            </ul>
            {catalog.page.next_cursor && (
              <button
                type="button"
                className="lc-db-admin-button"
                disabled={catalog.directoryLoading || writing}
                onClick={() => void catalog.loadDirectory(catalog.page.next_cursor ?? undefined)}
              >
                Load more sources
              </button>
            )}
          </div>
        </WorkspacePanel>
        <div className="lc-db-admin-detail">
          {catalog.busy === 'reading' && <p role="status">Checking source access…</p>}
          {catalog.message && (
            <p className="lc-db-admin-alert" role="alert">
              {catalog.message}
            </p>
          )}
          {catalog.notice && (
            <p className="lc-db-admin-notice" role="status">
              {catalog.notice}
            </p>
          )}
          {catalog.conflict && catalog.selected && (
            <button
              type="button"
              className="lc-db-admin-button"
              disabled={Boolean(catalog.busy)}
              onClick={() => catalog.selected && void catalog.select(catalog.selected, true)}
            >
              Reload current revision
            </button>
          )}
          {!source && !catalog.busy && !editing && !catalog.message && (
            <div className="lc-db-admin-card lc-db-admin-placeholder">
              <Icon name="database" />
              <p>Choose a connection to review its health, fields and access.</p>
            </div>
          )}
          {!source && catalog.selected && !catalog.busy && catalog.message && (
            <button
              type="button"
              className="lc-db-admin-button"
              onClick={() => catalog.selected && void catalog.select(catalog.selected)}
            >
              Retry source
            </button>
          )}
          {editing === 'registration' && (
            <section className="lc-db-admin-card lc-db-admin-card-body">
              <DatabaseConnectionForm
                busy={writing}
                blocked={locked}
                onError={catalog.denyIfUnauthorized}
                onCancel={() => {
                  catalog.clearSelection();
                  setEditing(undefined);
                  requestAnimationFrame(() => register.current?.focus());
                }}
                onSave={(input) =>
                  void catalog
                    .mutate(
                      (signal) => registerCatalogSource(input, signal),
                      'Database source registered.',
                      'Could not register this source. Check the approved policy and try again.',
                    )
                    .then((saved) => {
                      if (saved) setEditing(undefined);
                    })
                }
              />
            </section>
          )}
          {source && detail && (
            <WorkspacePanel
              workspace="admin-database-catalog"
              panel="details"
              label="database source details"
              className="lc-db-admin-card"
            >
              <div className="lc-db-admin-card-body">
                <header className="lc-db-admin-source-header">
                  <div>
                    <h3 ref={heading} tabIndex={-1}>
                      {source.name}
                    </h3>
                    <span className="lc-db-admin-policy">{source.policy_alias}</span>
                  </div>
                  {catalog.healthKnown && <Health source={source} />}
                </header>
                <div className="lc-db-admin-availability">
                  {catalog.healthKnown ? (
                    <Availability source={source} />
                  ) : (
                    <p>
                      {writing
                        ? 'Checking current status…'
                        : 'Status unavailable. Refresh to check again.'}
                    </p>
                  )}
                  {source.validated_at && (
                    <p>
                      Last validated{' '}
                      <time dateTime={source.validated_at}>
                        {new Date(source.validated_at).toLocaleString()}
                      </time>
                    </p>
                  )}
                </div>
                <div className="lc-db-admin-actions">
                  {source.state !== 'disabled' && (
                    <button
                      type="button"
                      className="lc-db-admin-button lc-db-admin-button-primary"
                      disabled={locked || Boolean(editing)}
                      onClick={() => setState('validate')}
                    >
                      Validate connection
                    </button>
                  )}
                  {!editing && (
                    <button
                      type="button"
                      className="lc-db-admin-button"
                      disabled={locked}
                      onClick={() => setEditing('connection')}
                    >
                      Edit connection
                    </button>
                  )}
                  {source.state !== 'disabled' && (
                    <button
                      type="button"
                      className="lc-db-admin-button lc-db-admin-button-danger"
                      disabled={locked || Boolean(editing)}
                      onClick={() => setConfirmation(true)}
                    >
                      Disable source
                    </button>
                  )}
                </div>
                {editing === 'connection' && (
                  <DatabaseConnectionForm
                    key={`connection:${source.id}`}
                    source={source}
                    busy={writing}
                    blocked={locked}
                    onError={catalog.denyIfUnauthorized}
                    onCancel={() => setEditing(undefined)}
                    onSave={(input) =>
                      void catalog
                        .mutate(
                          (signal) => updateCatalogSource(source.id, input, signal),
                          'Connection updated.',
                          'Could not save this connection. Try again.',
                        )
                        .then((saved) => {
                          if (saved) setEditing(undefined);
                        })
                    }
                  />
                )}
                <DatabaseViewEditor
                  key={`view:${source.id}`}
                  detail={detail}
                  blocked={
                    locked ||
                    Boolean(editing) ||
                    !catalog.healthKnown ||
                    source.state !== 'validated'
                  }
                  mutate={catalog.mutate}
                  onError={catalog.denyIfUnauthorized}
                />
              </div>
            </WorkspacePanel>
          )}
        </div>
      </div>
      {source && (
        <ConfirmDialog
          open={confirmation}
          title={`Disable ${source.name}?`}
          description="Readers will lose query access as soon as this change is saved."
          confirmLabel="Disable source"
          busyLabel="Disabling…"
          busy={writing}
          onConfirm={() => setState('disable')}
          onCancel={() => setConfirmation(false)}
        />
      )}
    </section>
  );
}
