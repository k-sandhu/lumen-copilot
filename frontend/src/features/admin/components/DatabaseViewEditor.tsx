import { useState, type FormEvent } from 'react';
import {
  saveCatalogView,
  verifyCatalogExample,
  type CatalogFieldInput,
  type CatalogFieldPolicy,
  type CatalogSourceDetail,
  type CatalogView,
} from '@/api/adminDatabaseCatalog';
import { parseDatabaseParameters } from '@/api/databaseParameters';
import { useDatabaseCatalogAdmin } from '../model/useDatabaseCatalogAdmin';
import { DatabaseViewGrants } from './DatabaseViewGrants';

type Mutate = ReturnType<typeof useDatabaseCatalogAdmin>['mutate'];
const fieldOptions = [
  ['discoverable', 'Discoverable'],
  ['selectable', 'Selectable'],
  ['filterable', 'Filterable'],
  ['groupable', 'Groupable'],
  ['sortable', 'Sortable'],
  ['model_visible', 'Visible to models'],
] as const satisfies ReadonlyArray<readonly [keyof CatalogFieldPolicy, string]>;

interface EditorProps {
  detail: CatalogSourceDetail;
  blocked: boolean;
  mutate: Mutate;
  onError: (error: unknown) => void;
}

export function DatabaseViewEditor({ detail, ...props }: EditorProps) {
  const [alias, setAlias] = useState('');
  const [mode, setMode] = useState<'curate' | 'example'>();
  const view = detail.views.find((item) => item.alias === alias) ?? detail.views[0];
  if (!view) return null;
  return (
    <section className="lc-db-admin-view">
      <div className="lc-db-admin-view-heading">
        <div>
          <h4>Approved views</h4>
          <p className="lc-db-admin-note">Manage field access inside the approved scope.</p>
        </div>
        <label className="lc-db-admin-field">
          View
          <select
            value={view.alias}
            disabled={Boolean(mode)}
            onChange={(event) => setAlias(event.target.value)}
          >
            {detail.views.map((item) => (
              <option key={item.alias} value={item.alias}>
                {item.label}
              </option>
            ))}
          </select>
        </label>
      </div>
      <div className="lc-db-admin-view-status">
        <p>{view.description ?? 'This view has no description yet.'}</p>
        <p className="lc-db-admin-note">
          {view.columns.length} approved {view.columns.length === 1 ? 'field' : 'fields'} ·{' '}
          {view.grants.length} {view.grants.length === 1 ? 'grant' : 'grants'}
        </p>
      </div>
      {!mode && (
        <details className="lc-db-admin-column">
          <summary>View field policies</summary>
          <ul className="lc-db-admin-card-body lc-db-admin-field-summaries">
            {view.columns.map((field) => {
              const operations = fieldOptions.filter(([key]) => field.policy[key]);
              const properties = [field.kind, field.unit, field.currency].filter(Boolean);
              return (
                <li key={field.alias}>
                  <strong>{field.label}</strong>
                  <p className="lc-db-admin-note">{properties.join(' · ')}</p>
                  {field.description && <p>{field.description}</p>}
                  <p>
                    {operations.length
                      ? operations.map(([, label]) => label).join(', ')
                      : 'No operations enabled'}
                  </p>
                  <p className="lc-db-admin-note">
                    {field.policy.export_policy === 'allow' ? 'Export allowed' : 'Export denied'}
                  </p>
                </li>
              );
            })}
          </ul>
        </details>
      )}
      {detail.source.state === 'validated' && !mode && (
        <div className="lc-db-admin-actions">
          <button
            type="button"
            className="lc-db-admin-button"
            disabled={props.blocked}
            onClick={() => setMode('curate')}
          >
            Edit view
          </button>
          {view.description && view.examples.length < 32 && (
            <button
              type="button"
              className="lc-db-admin-button"
              disabled={props.blocked}
              onClick={() => setMode('example')}
            >
              Add verified example
            </button>
          )}
        </div>
      )}
      {mode === 'curate' && (
        <CurationForm
          key={view.alias}
          detail={detail}
          view={view}
          {...props}
          onClose={() => setMode(undefined)}
        />
      )}
      {mode === 'example' && (
        <ExampleForm
          key={view.alias}
          detail={detail}
          view={view}
          {...props}
          onClose={() => setMode(undefined)}
        />
      )}
      {view.examples.length > 0 && (
        <section className="lc-db-admin-examples">
          <h5>Verified examples</h5>
          <ul>
            {view.examples.map((example) => (
              <li key={example.id}>
                <span>{example.question}</span>
                <span className="lc-db-admin-policy">
                  {example.status === 'verified' ? 'Verified' : 'Review needed'}
                </span>
              </li>
            ))}
          </ul>
        </section>
      )}
    </section>
  );
}

type FormProps = EditorProps & { view: CatalogView; onClose: () => void };

function CurationForm({ detail, view, blocked, mutate, onError, onClose }: FormProps) {
  const [description, setDescription] = useState(view.description ?? '');
  const [columns, setColumns] = useState<CatalogFieldInput[]>(() =>
    view.columns.map(({ alias, description, unit, currency, policy }) => ({
      alias,
      description: description ?? '',
      unit,
      currency,
      policy,
    })),
  );
  const [grants, setGrants] = useState(view.grants);
  const [error, setError] = useState('');
  const allowed = columns
    .filter((column) => column.policy.discoverable)
    .map((column) => column.alias);

  function updateField(index: number, update: Partial<CatalogFieldInput>) {
    setColumns((previous) =>
      previous.map((field, current) => (current === index ? { ...field, ...update } : field)),
    );
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (blocked) return;
    if (!description.trim() || columns.some((column) => !column.description.trim())) {
      setError('Enter a description for the view and each approved field.');
      return;
    }
    if (grants.some((grant) => grant.columns.some((column) => !allowed.includes(column)))) {
      setError('Update grants that still include fields you made undiscoverable.');
      return;
    }
    const stale =
      columns.some((field) => {
        const approved = view.columns.find(
          (column) => column.alias === field.alias,
        )?.allowed_policy;
        return (
          !approved ||
          fieldOptions.some(([key]) => field.policy[key] && !approved[key]) ||
          (field.policy.export_policy === 'allow' && approved.export_policy === 'deny')
        );
      }) || columns.length !== view.columns.length;
    if (stale) {
      setError('The operator policy changed. Open the editor again to review the current fields.');
      return;
    }
    setError('');
    void mutate(
      (signal) =>
        saveCatalogView(
          detail.source.id,
          view.alias,
          {
            revision: detail.source.revision,
            description: description.trim(),
            columns: columns.map((column) => ({
              ...column,
              description: column.description.trim(),
              unit: column.unit?.trim() || null,
            })),
            grants,
          },
          signal,
        ),
      'View and grants saved.',
      'Could not save this view. Review the approved fields and directory grants.',
    ).then((saved) => {
      if (saved) onClose();
    });
  }

  return (
    <form className="lc-db-admin-form" onSubmit={submit}>
      <label className="lc-db-admin-field">
        View description
        <textarea
          required
          maxLength={1000}
          rows={3}
          value={description}
          onChange={(event) => setDescription(event.target.value)}
        />
      </label>
      <div className="lc-db-admin-fields">
        {columns.map((column, index) => {
          const approved = view.columns.find((field) => field.alias === column.alias);
          if (!approved) return null;
          return (
            <details key={column.alias} className="lc-db-admin-column">
              <summary>
                {approved.label}
                <span>{approved.kind}</span>
              </summary>
              <div className="lc-db-admin-card-body">
                <label className="lc-db-admin-field">
                  Field description
                  <textarea
                    rows={2}
                    maxLength={1000}
                    value={column.description}
                    onChange={(event) => updateField(index, { description: event.target.value })}
                  />
                </label>
                <div className="lc-db-admin-connection-grid">
                  <label className="lc-db-admin-field">
                    Unit
                    <input
                      maxLength={48}
                      value={column.unit ?? ''}
                      onChange={(event) => updateField(index, { unit: event.target.value || null })}
                    />
                  </label>
                  <label className="lc-db-admin-field">
                    Currency code
                    <input
                      maxLength={3}
                      pattern="[A-Z]{3}"
                      value={column.currency ?? ''}
                      onChange={(event) =>
                        updateField(index, { currency: event.target.value.toUpperCase() || null })
                      }
                    />
                  </label>
                </div>
                <fieldset className="lc-db-admin-options">
                  <legend>Field policy</legend>
                  {fieldOptions.map(([key, label]) => (
                    <label className="lc-db-admin-check" key={key}>
                      <input
                        type="checkbox"
                        checked={column.policy[key]}
                        disabled={!approved.allowed_policy[key] && !column.policy[key]}
                        onChange={(event) =>
                          updateField(index, {
                            policy: { ...column.policy, [key]: event.target.checked },
                          })
                        }
                      />
                      {label}
                    </label>
                  ))}
                </fieldset>
                <label className="lc-db-admin-field">
                  Export policy
                  <select
                    value={column.policy.export_policy}
                    onChange={(event) =>
                      updateField(index, {
                        policy: {
                          ...column.policy,
                          export_policy: event.target.value === 'allow' ? 'allow' : 'deny',
                        },
                      })
                    }
                  >
                    <option value="deny">Deny export</option>
                    {approved.allowed_policy.export_policy === 'allow' && (
                      <option value="allow">Allow export in authorized tools</option>
                    )}
                  </select>
                </label>
              </div>
            </details>
          );
        })}
      </div>
      <DatabaseViewGrants
        view={view}
        grants={grants}
        allowed={allowed}
        onChange={setGrants}
        onError={onError}
      />
      {error && (
        <p role="alert" className="lc-db-admin-alert">
          {error}
        </p>
      )}
      <div className="lc-db-admin-actions">
        <button
          type="submit"
          className="lc-db-admin-button lc-db-admin-button-primary"
          disabled={blocked}
        >
          Save view
        </button>
        <button type="button" className="lc-db-admin-button" onClick={onClose}>
          Cancel
        </button>
      </div>
    </form>
  );
}

function ExampleForm({ detail, view, blocked, mutate, onClose }: FormProps) {
  const [question, setQuestion] = useState('');
  const [statement, setStatement] = useState('');
  const [parameters, setParameters] = useState('{}');
  const [error, setError] = useState('');

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (blocked || !statement.trim() || !question.trim()) return;
    let values;
    try {
      values = parseDatabaseParameters(parameters);
    } catch (error) {
      setError(error instanceof Error ? error.message : 'Enter valid parameters.');
      return;
    }
    setError('');
    void mutate(
      (signal) =>
        verifyCatalogExample(
          detail.source.id,
          view.alias,
          {
            revision: detail.source.revision,
            question: question.trim(),
            statement: statement.trim(),
            parameters: values,
          },
          signal,
        ),
      'Example verified.',
      'Could not verify this example against the approved fields and query grammar.',
    ).then((saved) => {
      if (saved) onClose();
    });
  }

  return (
    <form className="lc-db-admin-form" onSubmit={submit} autoComplete="off">
      <p className="lc-db-admin-note">
        Verification checks the statement and parameters without reading rows.
      </p>
      <label className="lc-db-admin-field">
        Example question
        <textarea
          required
          maxLength={2000}
          rows={2}
          value={question}
          onChange={(event) => setQuestion(event.target.value)}
        />
      </label>
      <label className="lc-db-admin-field">
        Logical statement
        <textarea
          required
          maxLength={2048}
          rows={3}
          value={statement}
          spellCheck={false}
          className="font-mono"
          onChange={(event) => setStatement(event.target.value)}
        />
      </label>
      <label className="lc-db-admin-field">
        Parameters (JSON)
        <textarea
          required
          rows={2}
          value={parameters}
          spellCheck={false}
          className="font-mono"
          onChange={(event) => setParameters(event.target.value)}
        />
      </label>
      {error && (
        <p role="alert" className="lc-db-admin-alert">
          {error}
        </p>
      )}
      <div className="lc-db-admin-actions">
        <button
          type="submit"
          className="lc-db-admin-button lc-db-admin-button-primary"
          disabled={blocked}
        >
          Verify example
        </button>
        <button type="button" className="lc-db-admin-button" onClick={onClose}>
          Cancel
        </button>
      </div>
    </form>
  );
}
