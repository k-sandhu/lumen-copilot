import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError } from '@/api';
import {
  getCatalogSource,
  listCatalogSources,
  type CatalogSourceDetail,
  type CatalogSource,
  type CatalogSourcePage,
} from '@/api/adminDatabaseCatalog';
import { usePrincipalAbortScope } from '@/lib/usePrincipalAbortScope';

const emptyPage: CatalogSourcePage = { items: [], next_cursor: null };
type Work = (signal: AbortSignal) => Promise<CatalogSourceDetail>;

function unavailable(error: unknown) {
  return error instanceof ApiError && [401, 403].includes(error.status);
}

function mutationMessage(error: unknown, fallback: string) {
  if (!(error instanceof ApiError)) return fallback;
  if (error.status === 422) return 'Review the fields against the approved policy and try again.';
  if (error.status === 429) return 'Validation is temporarily limited. Try again in a moment.';
  return fallback;
}

export function useDatabaseCatalogAdmin() {
  const scope = usePrincipalAbortScope();
  const [page, setPage] = useState(emptyPage);
  const [directoryLoading, setDirectoryLoading] = useState(true);
  const [directoryError, setDirectoryError] = useState(false);
  const [denied, setDenied] = useState(false);
  const [selected, setSelected] = useState<string>();
  const [detail, setDetail] = useState<CatalogSourceDetail>();
  const [busy, setBusy] = useState<'reading' | 'writing'>();
  const [message, setMessage] = useState('');
  const [conflict, setConflict] = useState(false);
  const [notice, setNotice] = useState('');
  const [healthKnown, setHealthKnown] = useState(true);
  const closed = useRef(false);
  const removed = useRef(new Set<string>());
  const directoryRequest = useRef<symbol>();
  const detailRequest = useRef<AbortController>();

  const deny = useCallback(() => {
    closed.current = true;
    scope.current?.abort();
    setPage(emptyPage);
    setDetail(undefined);
    setSelected(undefined);
    setDenied(true);
  }, [scope]);

  const denyIfUnauthorized = useCallback(
    (error: unknown) => {
      if (unavailable(error)) deny();
    },
    [deny],
  );

  const loadDirectory = useCallback(
    async (cursor?: string) => {
      const signal = scope.current?.signal;
      if (!signal || signal.aborted || closed.current) return;
      const request = Symbol();
      directoryRequest.current = request;
      setDirectoryLoading(true);
      setDirectoryError(false);
      try {
        const result = await listCatalogSources(cursor, signal);
        if (signal.aborted || directoryRequest.current !== request) return;
        setPage((previous) => {
          const prior = new Map(previous.items.map((source) => [source.id, source]));
          const items = cursor ? new Map(prior) : new Map<string, CatalogSource>();
          for (const source of result.items) {
            if (removed.current.has(source.id)) continue;
            const old = prior.get(source.id);
            items.set(source.id, old && old.revision > source.revision ? old : source);
          }
          return { items: [...items.values()], next_cursor: result.next_cursor };
        });
      } catch (error) {
        if (signal.aborted || directoryRequest.current !== request) return;
        if (unavailable(error)) deny();
        else setDirectoryError(true);
      } finally {
        if (!signal.aborted && directoryRequest.current === request) setDirectoryLoading(false);
      }
    },
    [deny, scope],
  );

  useEffect(() => {
    void loadDirectory();
  }, [loadDirectory]);

  function clearSelection() {
    detailRequest.current?.abort();
    detailRequest.current = undefined;
    setSelected(undefined);
    setDetail(undefined);
    setBusy(undefined);
    setConflict(false);
    setMessage('');
    setNotice('');
    setHealthKnown(true);
  }

  function discardSource(id: string) {
    removed.current.add(id);
    clearSelection();
    setPage((previous) => ({
      ...previous,
      items: previous.items.filter((source) => source.id !== id),
    }));
    setMessage('This database source is no longer available.');
  }

  function publish(result: CatalogSourceDetail) {
    setSelected(result.source.id);
    setDetail(result);
    setConflict(false);
    setHealthKnown(true);
    setPage((previous) => {
      const exists = previous.items.some((source) => source.id === result.source.id);
      return {
        ...previous,
        items: exists
          ? previous.items.map((source) =>
              source.id === result.source.id ? result.source : source,
            )
          : [result.source, ...previous.items],
      };
    });
  }

  async function execute(
    id: string | undefined,
    work: Work,
    mode: 'reading' | 'writing',
    failure: string,
    success?: string,
    refreshHealthOnFailure = false,
  ) {
    const lifetime = scope.current?.signal;
    if (!lifetime || lifetime.aborted || closed.current) return false;
    detailRequest.current?.abort();
    const request = new AbortController();
    detailRequest.current = request;
    const signal = request.signal;
    const abort = () => request.abort();
    lifetime.addEventListener('abort', abort, { once: true });
    setBusy(mode);
    setMessage('');
    setNotice('');
    if (refreshHealthOnFailure) setHealthKnown(false);
    try {
      const result = await work(signal);
      if (signal.aborted || detailRequest.current !== request) return false;
      publish(result);
      if (success) setNotice(success);
      return true;
    } catch (error) {
      if (signal.aborted || detailRequest.current !== request) return false;
      if (unavailable(error)) deny();
      else if (id && error instanceof ApiError && error.status === 404) {
        discardSource(id);
      } else if (mode === 'writing' && error instanceof ApiError && error.status === 409 && id) {
        setConflict(true);
        setMessage('This source changed. Reload the current revision before saving your draft.');
      } else {
        setMessage(mutationMessage(error, failure));
        if (id && refreshHealthOnFailure) {
          try {
            const latest = await getCatalogSource(id, signal);
            if (!signal.aborted && detailRequest.current === request) publish(latest);
          } catch (recheckError) {
            if (!signal.aborted && detailRequest.current === request) {
              if (unavailable(recheckError)) deny();
              else if (recheckError instanceof ApiError && recheckError.status === 404)
                discardSource(id);
            }
          }
        }
      }
      return false;
    } finally {
      lifetime.removeEventListener('abort', abort);
      if (!signal.aborted && detailRequest.current === request) setBusy(undefined);
    }
  }

  async function select(id: string, preserveDraft = false) {
    if (!preserveDraft) {
      clearSelection();
      setSelected(id);
    }
    return execute(
      id,
      (signal) => getCatalogSource(id, signal),
      'reading',
      'Could not load this source. Try again.',
    );
  }

  return {
    page,
    directoryLoading,
    directoryError,
    denied,
    selected,
    detail,
    busy,
    message,
    notice,
    healthKnown,
    conflict,
    loadDirectory,
    clearSelection,
    select,
    denyIfUnauthorized,
    mutate(work: Work, success: string, failure: string, refreshHealthOnFailure = false) {
      return execute(selected, work, 'writing', failure, success, refreshHealthOnFailure);
    },
  };
}
