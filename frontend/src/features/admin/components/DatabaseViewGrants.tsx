import { useCallback, useEffect, useState } from 'react';
import { listGroups, listMembers, type Group, type Member } from '@/api';
import type { CatalogGrant, CatalogView } from '@/api/adminDatabaseCatalog';
import { usePrincipalAbortScope } from '@/lib/usePrincipalAbortScope';

interface Props {
  view: CatalogView;
  grants: CatalogGrant[];
  allowed: string[];
  onChange: (next: CatalogGrant[]) => void;
  onError: (error: unknown) => void;
}

export function DatabaseViewGrants({ view, grants, allowed, onChange, onError }: Props) {
  const [members, setMembers] = useState<Member[]>([]);
  const [groups, setGroups] = useState<Group[]>([]);
  const [cursor, setCursor] = useState<string | null>();
  const [kind, setKind] = useState<CatalogGrant['kind']>('user');
  const [subject, setSubject] = useState('');
  const [fields, setFields] = useState<string[]>([]);
  const [memberState, setMemberState] = useState<'loading' | 'error' | 'ready'>('loading');
  const [groupState, setGroupState] = useState<'loading' | 'error' | 'ready'>('loading');
  const scope = usePrincipalAbortScope();
  const columns = view.columns.filter((column) => allowed.includes(column.alias));
  const subjects =
    kind === 'user'
      ? members.map((member) => ({ id: member.id, label: member.email }))
      : groups.map((group) => ({ id: group.id, label: group.name }));
  const status = kind === 'user' ? memberState : groupState;

  const fetchMembers = useCallback(
    async (next?: string) => {
      const signal = scope.current?.signal;
      if (!signal || signal.aborted) return;
      setMemberState('loading');
      try {
        const page = await listMembers({ limit: 50, cursor: next }, signal, { cache: 'no-store' });
        if (signal.aborted) return;
        setMembers((previous) => (next ? [...previous, ...page.items] : page.items));
        setCursor(page.next_cursor);
        setMemberState('ready');
      } catch (error) {
        if (signal.aborted) return;
        onError(error);
        setMemberState('error');
      }
    },
    [onError, scope],
  );

  const fetchGroups = useCallback(async () => {
    const signal = scope.current?.signal;
    if (!signal || signal.aborted) return;
    setGroupState('loading');
    try {
      const page = await listGroups(signal, { cache: 'no-store' });
      if (signal.aborted) return;
      setGroups(page.items);
      setGroupState('ready');
    } catch (error) {
      if (signal.aborted) return;
      onError(error);
      setGroupState('error');
    }
  }, [onError, scope]);

  useEffect(() => {
    void fetchMembers();
    void fetchGroups();
  }, [fetchGroups, fetchMembers]);

  function grantLabel(grant: CatalogGrant) {
    if (grant.kind === 'user') {
      return members.find((member) => member.id === grant.subject_id)?.email ?? 'Person';
    }
    return groups.find((group) => group.id === grant.subject_id)?.name ?? 'Group';
  }

  function addGrant() {
    const selectedColumns = fields.filter((field) => allowed.includes(field));
    if (!subject || selectedColumns.length === 0) return;
    const existing = grants.find((grant) => grant.kind === kind && grant.subject_id === subject);
    const next = { kind, subject_id: subject, columns: selectedColumns };
    onChange(
      existing ? grants.map((grant) => (grant === existing ? next : grant)) : [...grants, next],
    );
    setSubject('');
    setFields([]);
  }

  return (
    <fieldset className="lc-db-admin-fields lc-db-admin-grants">
      <legend>View grants</legend>
      {grants.length === 0 ? (
        <p className="lc-db-admin-note">No people or groups have been granted fields.</p>
      ) : (
        <ul className="lc-db-admin-grant-list">
          {grants.map((grant, index) => (
            <li key={`${grant.kind}:${grant.subject_id}`}>
              <div>
                <strong>{grantLabel(grant)}</strong>
                <p>
                  {grant.columns
                    .map(
                      (alias) =>
                        view.columns.find((column) => column.alias === alias)?.label ?? alias,
                    )
                    .join(', ')}
                </p>
              </div>
              <button
                type="button"
                className="lc-db-admin-button lc-db-admin-button-danger"
                aria-label={`Remove grant for ${grantLabel(grant)}`}
                onClick={() => onChange(grants.filter((_, current) => current !== index))}
              >
                Remove
              </button>
            </li>
          ))}
        </ul>
      )}
      <div className="lc-db-admin-connection-grid">
        <label>
          Grant to
          <select
            value={kind}
            onChange={(event) => {
              setKind(event.target.value === 'group' ? 'group' : 'user');
              setSubject('');
              setFields([]);
            }}
          >
            <option value="user">Person</option>
            <option value="group">Group</option>
          </select>
        </label>
        <label>
          {kind === 'user' ? 'Person' : 'Group'}
          <select
            value={subject}
            disabled={status === 'loading' || subjects.length === 0}
            onChange={(event) => {
              const id = event.target.value;
              setSubject(id);
              setFields(
                grants.find((grant) => grant.kind === kind && grant.subject_id === id)?.columns ??
                  [],
              );
            }}
          >
            <option value="">
              {status === 'loading'
                ? 'Loading directory…'
                : kind === 'user'
                  ? 'Choose a person'
                  : 'Choose a group'}
            </option>
            {subjects.map((item) => (
              <option key={item.id} value={item.id}>
                {item.label}
              </option>
            ))}
          </select>
        </label>
      </div>
      {status === 'error' && (
        <div className="lc-db-admin-actions">
          <span role="alert">Could not load the directory.</span>
          <button
            type="button"
            className="lc-db-admin-button"
            onClick={() =>
              kind === 'user' ? void fetchMembers(cursor ?? undefined) : void fetchGroups()
            }
          >
            Retry directory
          </button>
        </div>
      )}
      {status === 'ready' && !subjects.length && <p>No entries in this directory.</p>}
      {kind === 'user' && cursor && (
        <button
          type="button"
          className="lc-db-admin-button"
          disabled={memberState === 'loading'}
          onClick={() => void fetchMembers(cursor)}
        >
          Load more people
        </button>
      )}
      {subject && (
        <>
          <fieldset className="lc-db-admin-options">
            <legend>Approved fields for this grant</legend>
            {columns.map((column) => (
              <label key={column.alias} className="lc-db-admin-check">
                <input
                  type="checkbox"
                  checked={fields.includes(column.alias)}
                  onChange={(event) =>
                    setFields((previous) =>
                      event.target.checked
                        ? [...previous, column.alias]
                        : previous.filter((alias) => alias !== column.alias),
                    )
                  }
                />
                {column.label}
              </label>
            ))}
          </fieldset>
          <button
            type="button"
            className="lc-db-admin-button"
            disabled={
              !fields.some((field) => allowed.includes(field)) ||
              (grants.length >= 100 &&
                !grants.some((grant) => grant.kind === kind && grant.subject_id === subject))
            }
            onClick={addGrant}
          >
            {grants.some((grant) => grant.kind === kind && grant.subject_id === subject)
              ? 'Update grant'
              : 'Add grant'}
          </button>
        </>
      )}
    </fieldset>
  );
}
