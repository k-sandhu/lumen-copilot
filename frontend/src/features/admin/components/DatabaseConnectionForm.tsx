import { useEffect, useId, useRef, useState, type FormEvent } from 'react';
import {
  listConnectionPolicies,
  type CatalogConnectionInput,
  type CatalogSource,
  type CatalogSourceCreate,
  type CatalogSourceUpdate,
  type DatabaseConnectionPolicy,
} from '@/api/adminDatabaseCatalog';
import { SecretInput } from '@/components/SecretInput';
import { usePrincipalAbortScope } from '@/lib/usePrincipalAbortScope';

type Props = {
  busy: boolean;
  blocked: boolean;
  onCancel: () => void;
  onError: (error: unknown) => void;
} & (
  | { source?: undefined; onSave: (input: CatalogSourceCreate) => void }
  | { source: CatalogSource; onSave: (input: CatalogSourceUpdate) => void }
);

export function DatabaseConnectionForm(props: Props) {
  const { source, busy, blocked, onCancel, onError } = props;
  const [name, setName] = useState(source?.name ?? '');
  const [policy, setPolicy] = useState('');
  const [host, setHost] = useState('');
  const [port, setPort] = useState('5432');
  const [database, setDatabase] = useState('');
  const [secret, setSecret] = useState('');
  const [policies, setPolicies] = useState<DatabaseConnectionPolicy[]>();
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const nameInput = useRef<HTMLInputElement>(null);
  const scope = usePrincipalAbortScope();
  const secretId = useId();
  const secretHint = useId();
  const [replacing, setReplacing] = useState(false);
  const needsConnection = !source || replacing;

  useEffect(() => {
    nameInput.current?.focus();
  }, []);

  useEffect(() => {
    const lifetime = scope.current?.signal;
    if (source || !lifetime || lifetime.aborted) return;
    let active = true;
    void listConnectionPolicies(lifetime).then(
      (result) => {
        if (active && !lifetime.aborted) setPolicies(result.items);
      },
      (error: unknown) => {
        if (active && !lifetime.aborted) {
          onError(error);
          setFailed(true);
        }
      },
    );
    return () => {
      active = false;
    };
  }, [attempt, onError, scope, source]);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!name.trim() || busy || blocked || (!source && !policy)) return;
    const connection: CatalogConnectionInput = {
      host: host.trim(),
      port: Number(port),
      database: database.trim(),
      tls_mode: 'verify-full',
    };
    const secret_ref = secret.trim();
    if (needsConnection && (!connection.host || !connection.database || !secret_ref)) return;
    if (props.source) {
      props.onSave({
        revision: props.source.revision,
        name: name.trim(),
        ...(replacing ? { connection, secret_ref } : {}),
      });
    } else {
      props.onSave({ name: name.trim(), policy_alias: policy, connection, secret_ref });
    }
  }

  return (
    <form className="lc-db-admin-form" onSubmit={submit} autoComplete="off">
      <fieldset disabled={busy} className="lc-db-admin-fields">
        <legend>{source ? 'Edit connection' : 'Register a database source'}</legend>
        <label>
          Source name
          <input
            ref={nameInput}
            required
            maxLength={100}
            value={name}
            onChange={(event) => setName(event.target.value)}
          />
        </label>
        {!source && (
          <>
            <label>
              Connection policy
              <select
                required
                value={policy}
                disabled={!policies?.length}
                onChange={(event) => setPolicy(event.target.value)}
              >
                <option value="">
                  {policies ? 'Choose an approved policy' : 'Loading policies…'}
                </option>
                {policies?.map((item) => (
                  <option key={item.policy_alias} value={item.policy_alias}>
                    {item.label}
                  </option>
                ))}
              </select>
            </label>
            {failed && (
              <div className="lc-db-admin-actions">
                <span role="alert">Could not load approved policies.</span>
                <button
                  type="button"
                  className="lc-db-admin-button"
                  onClick={() => {
                    setFailed(false);
                    setAttempt((value) => value + 1);
                  }}
                >
                  Retry policies
                </button>
              </div>
            )}
            {policies?.length === 0 && (
              <p>No connection policies are configured. Ask your operator to approve one.</p>
            )}
          </>
        )}
        {source && (
          <label className="lc-db-admin-check">
            <input
              type="checkbox"
              checked={replacing}
              onChange={(event) => {
                setReplacing(event.target.checked);
                if (!event.target.checked) {
                  setSecret('');
                  setHost('');
                  setPort('5432');
                  setDatabase('');
                }
              }}
            />
            Replace connection and credential
          </label>
        )}
        {needsConnection && (
          <>
            <div className="lc-db-admin-connection-grid">
              <label>
                Host
                <input
                  required
                  maxLength={253}
                  spellCheck={false}
                  value={host}
                  onChange={(event) => setHost(event.target.value)}
                />
              </label>
              <label>
                Port
                <input
                  required
                  type="number"
                  min={1}
                  max={65535}
                  inputMode="numeric"
                  value={port}
                  onChange={(event) => setPort(event.target.value)}
                />
              </label>
            </div>
            <label>
              Database name
              <input
                required
                maxLength={63}
                value={database}
                spellCheck={false}
                onChange={(event) => setDatabase(event.target.value)}
              />
            </label>
            <p className="lc-db-admin-note">TLS verifies the certificate and hostname.</p>
            <div className="lc-db-admin-field">
              <label htmlFor={secretId}>Credential reference</label>
              <SecretInput
                id={secretId}
                name="postgres-credential-reference"
                purpose="new-secret"
                revealLabel="credential reference"
                aria-describedby={secretHint}
                required
                maxLength={36}
                pattern="[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}"
                value={secret}
                onValueChange={setSecret}
              />
              <p id={secretHint} className="lc-db-admin-note">
                Enter the credential reference provided by your operator.
              </p>
            </div>
          </>
        )}
      </fieldset>
      <div className="lc-db-admin-actions">
        <button
          type="submit"
          className="lc-db-admin-button lc-db-admin-button-primary"
          disabled={busy || blocked || (!source && !policy)}
        >
          {busy ? 'Saving…' : source ? 'Save connection' : 'Register connection'}
        </button>
        <button type="button" className="lc-db-admin-button" disabled={busy} onClick={onCancel}>
          Cancel
        </button>
      </div>
    </form>
  );
}
