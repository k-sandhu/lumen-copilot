import { useCallback, useLayoutEffect, useRef, useState } from 'react';
import {
  ApiError,
  listDatabaseSources,
  planDatabaseQuery,
  runDatabaseQuery,
  type DatabaseCatalog,
  type DatabasePage,
  type DatabaseParameters,
  type DatabaseQuery,
} from '@/api';
import { registerPrincipalScopedReset } from '@/lib/principalScopedState';

type Scope = { connection: string; view: string };
type Catalog = { status: 'loading' | 'error' } | { status: 'ready'; data: DatabaseCatalog };
type Pending = 'planning' | 'querying';

export interface DatabaseResult {
  page: DatabasePage;
  input: DatabaseQuery;
  pageNumber: number;
}

const emptyScope: Scope = { connection: '', view: '' };
const parameterName = /^[a-z_][a-z0-9_]{0,39}$/;

function parseParameters(text: string): DatabaseParameters {
  const value: unknown = JSON.parse(text);
  if (value === null || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('Enter parameters as a JSON object.');
  }
  const entries = Object.entries(value) as Array<[string, unknown]>;
  if (entries.length > 8) throw new Error('Use up to eight parameters.');
  const parameters: Array<[string, string | number | boolean]> = [];
  for (const [name, item] of entries) {
    if (!parameterName.test(name)) throw new Error('Use lowercase parameter names.');
    if (
      typeof item === 'string' &&
      new TextEncoder().encode(item).length <= 4096 &&
      !item.includes('\0')
    ) {
      parameters.push([name, item]);
    } else if (
      typeof item === 'boolean' ||
      (typeof item === 'number' && Number.isSafeInteger(item))
    ) {
      parameters.push([name, item]);
    } else {
      throw new Error('Use strings, exact integers, or booleans for parameters.');
    }
  }
  return Object.fromEntries(parameters);
}

function matchesScope(a: Scope, b: Scope) {
  return a.connection === b.connection && a.view === b.view;
}

export function useDatabaseWorkspace() {
  const [catalog, setCatalog] = useState<Catalog>({ status: 'loading' });
  const [scope, setScope] = useState<Scope>(emptyScope);
  const [question, setQuestion] = useState('');
  const [statement, setStatement] = useState('');
  const [parameters, setParameters] = useState('{}');
  const [pending, setPending] = useState<Pending | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [result, setResult] = useState<DatabaseResult | null>(null);
  const catalogJob = useRef<AbortController>();
  const operation = useRef<{ controller: AbortController; kind: Pending }>();

  const dismissOperation = useCallback(() => {
    operation.current?.controller.abort();
    operation.current = undefined;
    setPending(null);
  }, []);

  const clearScopeData = useCallback(() => {
    dismissOperation();
    setResult(null);
    setQuestion('');
    setStatement('');
    setParameters('{}');
    setError(null);
    setNotice(null);
  }, [dismissOperation]);

  const refreshCatalog = useCallback(() => {
    if (catalogJob.current) return;
    clearScopeData();
    setCatalog({ status: 'loading' });
    const controller = new AbortController();
    catalogJob.current = controller;
    void listDatabaseSources(controller.signal)
      .then((data) => {
        if (controller.signal.aborted) return;
        setScope((current) => {
          const source = data.sources.find((item) => item.connection === current.connection);
          if (!source) return emptyScope;
          return source.views.some((item) => item.view === current.view)
            ? current
            : { connection: current.connection, view: '' };
        });
        setCatalog({ status: 'ready', data });
      })
      .catch(() => {
        if (!controller.signal.aborted) setCatalog({ status: 'error' });
      })
      .finally(() => {
        if (catalogJob.current === controller) catalogJob.current = undefined;
      });
  }, [clearScopeData]);

  useLayoutEffect(() => {
    refreshCatalog();
    const abortCatalog = () => {
      catalogJob.current?.abort();
      catalogJob.current = undefined;
    };
    const discard = () => {
      abortCatalog();
      clearScopeData();
      setCatalog({ status: 'loading' });
      setScope(emptyScope);
    };
    const unregister = registerPrincipalScopedReset(discard);
    const restored = (event: PageTransitionEvent) => {
      if (event.persisted) refreshCatalog();
    };
    window.addEventListener('focus', refreshCatalog);
    window.addEventListener('pagehide', discard);
    window.addEventListener('pageshow', restored);
    return () => {
      unregister();
      window.removeEventListener('focus', refreshCatalog);
      window.removeEventListener('pagehide', discard);
      window.removeEventListener('pageshow', restored);
      abortCatalog();
      operation.current?.controller.abort();
      operation.current = undefined;
    };
  }, [clearScopeData, refreshCatalog]);

  const sources = catalog.status === 'ready' ? catalog.data.sources : [];
  const selectedSource = sources.find((item) => item.connection === scope.connection);
  const selectedView = selectedSource?.views.find((item) => item.view === scope.view);

  function select(next: Scope) {
    if (!matchesScope(scope, next)) clearScopeData();
    setScope(next);
  }

  function begin(kind: Pending) {
    if (operation.current) return null;
    const controller = new AbortController();
    operation.current = { controller, kind };
    setPending(kind);
    setError(null);
    setNotice(null);
    return controller;
  }

  function finish(controller: AbortController) {
    if (operation.current?.controller === controller) {
      operation.current = undefined;
      setPending(null);
    }
  }

  async function plan() {
    if (!selectedView || !question.trim()) return;
    const controller = begin('planning');
    if (!controller) return;
    try {
      const draft = await planDatabaseQuery({ ...scope, question }, controller.signal);
      if (controller.signal.aborted) return;
      if (!matchesScope(scope, draft)) throw new Error('Mismatched database scope.');
      setStatement(draft.statement);
      setParameters(JSON.stringify(draft.parameters, null, 2));
      setNotice('Draft ready. Review the SQL before running it.');
    } catch (cause) {
      if (controller.signal.aborted) return;
      if (cause instanceof ApiError && [401, 404].includes(cause.status)) refreshCatalog();
      setError(
        'Could not draft a query. Try “how many rows?” or use SQL for filters and other conditions.',
      );
    } finally {
      finish(controller);
    }
  }

  async function execute(input: DatabaseQuery, pageNumber: number) {
    const controller = begin('querying');
    if (!controller) return;
    setResult(null);
    try {
      const page = await runDatabaseQuery(input, controller.signal);
      if (controller.signal.aborted) return;
      if (!matchesScope(input, page.evidence)) throw new Error('Mismatched database scope.');
      setResult({ page, input, pageNumber });
      setNotice(page.rows.length === 0 ? 'Query finished with no rows.' : 'Query finished.');
    } catch (cause) {
      if (controller.signal.aborted) return;
      if (cause instanceof ApiError && [401, 403, 404].includes(cause.status)) {
        refreshCatalog();
        setError('Access to the view changed. Choose an available view.');
      } else {
        setError('Could not run the query. Review the SQL or run it again.');
      }
    } finally {
      finish(controller);
    }
  }

  function run() {
    if (!selectedView || !statement.trim() || operation.current) return;
    let parsed: DatabaseParameters;
    try {
      parsed = parseParameters(parameters);
    } catch (cause) {
      setNotice(null);
      setError(
        cause instanceof SyntaxError ? 'Enter valid JSON parameters.' : (cause as Error).message,
      );
      return;
    }
    void execute({ ...scope, statement, parameters: parsed }, 1);
  }

  function nextPage() {
    if (!result?.page.next_cursor) return;
    void execute({ ...result.input, cursor: result.page.next_cursor }, result.pageNumber + 1);
  }

  function stop() {
    const kind = operation.current?.kind;
    dismissOperation();
    if (kind) setNotice(kind === 'planning' ? 'Draft stopped.' : 'Query stopped.');
  }

  const onResultVisibility = useCallback(
    (hidden: boolean) => {
      if (!hidden) return;
      if (operation.current?.kind === 'querying') dismissOperation();
      setResult(null);
    },
    [dismissOperation],
  );

  return {
    catalog: catalog.status,
    sources,
    selectedSource,
    selectedView,
    scope,
    select,
    question,
    setQuestion,
    statement,
    setStatement,
    parameters,
    setParameters,
    pending,
    error,
    notice,
    result,
    refreshCatalog,
    onResultVisibility,
    plan,
    run,
    nextPage,
    stop,
  };
}
