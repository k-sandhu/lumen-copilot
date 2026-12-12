import { useCallback, useLayoutEffect, useRef, useState } from 'react';
import {
  ApiError,
  cancelDatabaseQuery,
  executeGovernedSql,
  openGovernedCell,
  planGovernedSql,
  type ChatSqlResult,
  listDatabaseSources,
  planDatabaseQuery,
  runDatabaseQuery,
  type DatabaseCatalog,
  type DatabasePage,
  type DatabaseParameters,
  type DatabaseQuery,
} from '@/api';
import { parseDatabaseParameters } from '@/api/databaseParameters';
import { registerPrincipalScopedReset } from '@/lib/principalScopedState';
import type { DatabaseScope } from '../links';
import { hasCompleteEvidence, matchesCell } from './chatEvidence';

type Scope = DatabaseScope;
type Catalog = { status: 'loading' | 'error' } | { status: 'ready'; data: DatabaseCatalog };
type Operation =
  | { kind: 'planning' | 'stopping' | 'checking' }
  | { kind: 'querying'; operationId: string };
type Pending = Operation['kind'];

export interface DatabaseResult {
  page: DatabasePage;
  input: Omit<DatabaseQuery, 'operation_id'>;
  pageNumber: number;
  chat?: ChatSqlResult & { expiresAt: number; focusIndex?: number };
}

const emptyScope: Scope = { connection: '', view: '' };
const stopResponseTimeoutMs = 5_000;
const stopUnconfirmed = 'Could not confirm the query ended. No results were shown.';

function matchesScope(a: Scope, b: Scope) {
  return a.connection === b.connection && a.view === b.view;
}

function queryErrorMessage(cause: unknown) {
  const code = cause instanceof ApiError ? cause.problem?.code : undefined;
  switch (code) {
    case 'direct_query_busy':
      return 'The database is busy. Try again later.';
    case 'database_daily_limit':
      return 'The daily query limit was reached. Try again after midnight UTC.';
    case 'database_cleanup_pending':
      return 'The database is still ending this query. No results were shown.';
    case 'database_operation_conflict':
    case 'database_stopped':
      return 'This query could not continue. Run it again when the view is available.';
    default:
      return 'Could not run the query. Review the SQL or run it again.';
  }
}

export function useDatabaseWorkspace(
  initialScope?: Scope,
  mode: 'workspace' | 'chat' = 'workspace',
) {
  const chat = mode === 'chat';
  const [catalog, setCatalog] = useState<Catalog>({ status: 'loading' });
  const [scope, setScope] = useState<Scope>(emptyScope);
  const [question, setQuestion] = useState('');
  const [statement, setStatement] = useState<string | null>(null);
  const [parameters, setParameters] = useState('{}');
  const [pending, setPending] = useState<Pending | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [result, setResult] = useState<DatabaseResult | null>(null);
  const catalogJob = useRef<AbortController>();
  const linkedScope = useRef(initialScope);
  const operation = useRef<Operation & { controller: AbortController }>();
  const expiresAt = result?.chat?.expiresAt;
  useLayoutEffect(() => {
    if (!expiresAt) return;
    const timeout = window.setTimeout(() => {
      setResult(null);
      setNotice('This private answer expired. Run again to request a new read.');
    }, expiresAt - Date.now());
    return () => window.clearTimeout(timeout);
  }, [expiresAt]);

  const dismissOperation = useCallback(() => {
    operation.current?.controller.abort();
    operation.current = undefined;
    setPending(null);
  }, []);

  const clearScopeData = useCallback(() => {
    dismissOperation();
    setResult(null);
    setQuestion('');
    setStatement(null);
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
        const requested = linkedScope.current;
        linkedScope.current = undefined;
        setScope((current) => {
          const target = requested ?? current;
          const source = data.sources.find((item) => item.connection === target.connection);
          if (!source) return emptyScope;
          if (!target.view || source.views.some((item) => item.view === target.view)) return target;
          return requested ? emptyScope : { connection: target.connection, view: '' };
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
  const linkUnavailable =
    catalog.status === 'ready' &&
    initialScope !== undefined &&
    !scope.connection &&
    !sources.some(
      (source) =>
        source.connection === initialScope.connection &&
        (!initialScope.view || source.views.some((view) => view.view === initialScope.view)),
    );

  function select(next: Scope) {
    if (!matchesScope(scope, next)) clearScopeData();
    setScope(next);
  }

  function begin(stage: Operation) {
    if (operation.current) return null;
    const controller = new AbortController();
    operation.current = { controller, ...stage };
    setPending(stage.kind);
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
    const controller = begin({ kind: 'planning' });
    if (!controller) return;
    try {
      if (chat) {
        setResult(null);
        setStatement(null);
        setParameters('{}');
      }
      const planner = chat ? planGovernedSql : planDatabaseQuery;
      const draft = await planner({ ...scope, question }, controller.signal);
      if (controller.signal.aborted) return;
      if (!matchesScope(scope, draft)) throw new Error('Mismatched database scope.');
      setStatement(draft.statement);
      setParameters(JSON.stringify(draft.parameters, null, 2));
      setNotice('Draft ready. Review the SQL before running it.');
    } catch (cause) {
      if (controller.signal.aborted) return;
      if (cause instanceof ApiError && [401, 403, 404].includes(cause.status)) refreshCatalog();
      setError(
        'Could not draft a query. Try “how many rows?” or use SQL for filters and other conditions.',
      );
    } finally {
      finish(controller);
    }
  }

  async function execute(input: DatabaseResult['input'], pageNumber: number) {
    const operationId = crypto.randomUUID();
    const controller = begin({ kind: 'querying', operationId });
    if (!controller) return;
    setResult(null);
    try {
      const query = { ...input, operation_id: operationId };
      // Start the client deadline before dispatch so a slow response never extends a turn.
      const deadline = Date.now() + 300_000;
      const answer = chat ? await executeGovernedSql(query, controller.signal) : null;
      const page = chat ? answer?.page : await runDatabaseQuery(query, controller.signal);
      if (controller.signal.aborted) return;
      if (!page || !matchesScope(input, page.evidence))
        throw new Error('Mismatched database scope.');
      if (chat && (!answer || !hasCompleteEvidence(answer) || deadline <= Date.now())) {
        throw new Error('Invalid private evidence.');
      }
      setResult({
        page,
        input,
        pageNumber,
        chat: answer ? { ...answer, expiresAt: deadline } : undefined,
      });
      setNotice(page.rows.length === 0 ? 'Query finished with no rows.' : 'Query finished.');
    } catch (cause) {
      if (controller.signal.aborted) return;
      if (cause instanceof ApiError && [401, 403, 404].includes(cause.status)) {
        refreshCatalog();
        setError('This view is no longer available. Choose an available view.');
      } else {
        setError(queryErrorMessage(cause));
      }
    } finally {
      finish(controller);
    }
  }

  function run() {
    if (!selectedView || !statement?.trim() || operation.current) return;
    let parsed: DatabaseParameters;
    try {
      parsed = parseDatabaseParameters(parameters);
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
    if (chat || !result?.page.next_cursor) return;
    void execute({ ...result.input, cursor: result.page.next_cursor }, result.pageNumber + 1);
  }

  async function openCell(index: number) {
    const evidence = result?.chat;
    const citation = evidence?.citations[index];
    if (!result || !evidence || !citation) return;
    const controller = begin({ kind: 'checking' });
    if (!controller) return;
    // Remove all dependent content before reauthorization. Never rerun the query.
    setResult(null);
    try {
      const cell = await openGovernedCell(
        { snapshot: evidence.snapshot, citation },
        controller.signal,
      );
      if (controller.signal.aborted) return;
      if (Date.now() >= evidence.expiresAt || !matchesCell(evidence, index, cell)) {
        throw new Error('Evidence mismatch.');
      }
      setResult({ ...result, chat: { ...evidence, focusIndex: index } });
      setNotice('Cell verified.');
    } catch {
      if (controller.signal.aborted) return;
      refreshCatalog();
      setError('Could not verify this cell. The answer was removed. Check access and try again.');
    } finally {
      finish(controller);
    }
  }

  async function stop() {
    const running = operation.current;
    if (!running || running.kind === 'stopping') return;
    dismissOperation();
    if (running.kind !== 'querying') {
      setNotice(
        running.kind === 'checking' ? 'Verification stopped. Answer removed.' : 'Draft stopped.',
      );
      return;
    }
    // The Stop POST must survive aborting the original query transport.
    const controller = begin({ kind: 'stopping' });
    if (!controller) return;
    const timeout = window.setTimeout(() => {
      controller.abort();
      setError(stopUnconfirmed);
      finish(controller);
    }, stopResponseTimeoutMs);
    controller.signal.addEventListener('abort', () => window.clearTimeout(timeout), { once: true });
    try {
      const acknowledgement = await cancelDatabaseQuery(
        { operation_id: running.operationId },
        controller.signal,
      );
      if (controller.signal.aborted) return;
      if (acknowledgement.status === 'settled') {
        setNotice('Query ended. No results were shown.');
      } else if (acknowledgement.status === 'requested') {
        setNotice('Stop requested. The query may still be ending.');
      } else {
        setError(stopUnconfirmed);
      }
    } catch {
      if (!controller.signal.aborted) setError(stopUnconfirmed);
    } finally {
      window.clearTimeout(timeout);
      finish(controller);
    }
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
    linkUnavailable,
    scope,
    select,
    question,
    setQuestion: (next: string) => {
      if (chat) clearScopeData();
      setQuestion(next);
    },
    draftReady: statement !== null,
    statement: statement ?? '',
    setStatement: (next: string) => {
      if (chat) setResult(null);
      setStatement(next);
    },
    parameters,
    setParameters: (next: string) => {
      if (chat) setResult(null);
      setParameters(next);
    },
    pending,
    error,
    notice,
    result,
    refreshCatalog,
    onResultVisibility,
    plan,
    run,
    nextPage,
    openCell,
    stop,
  };
}
