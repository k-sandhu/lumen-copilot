/* eslint-disable react-refresh/only-export-components */
import {
  createContext,
  useCallback,
  useContext,
  useLayoutEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react';

const STORAGE_PREFIX = 'lumen:workspace-panels:v1:';

type SizeClass = 'narrow' | 'wide';
export interface PanelOptions {
  width?: number;
  height?: number;
  hidden?: boolean;
}

interface Scope {
  account: string | null;
  sizeClass: SizeClass;
  revision: number;
  isCurrent: (account: string) => boolean;
  resetAll: () => void;
}

function sizeClass(): SizeClass {
  return typeof window !== 'undefined' && window.innerWidth <= 880 ? 'narrow' : 'wide';
}

const PreferenceContext = createContext<Scope>({
  account: null,
  sizeClass: 'wide',
  revision: 0,
  isCurrent: () => false,
  resetAll: () => undefined,
});

export function WorkspacePanelPreferences({
  account,
  stillCurrent,
  children,
}: {
  account: string | null;
  stillCurrent?: (account: string) => boolean;
  children: ReactNode;
}) {
  const [currentSize, setSize] = useState(sizeClass);
  const [revision, setRevision] = useState(0);
  useLayoutEffect(() => {
    const resize = () => setSize(sizeClass());
    window.addEventListener('resize', resize);
    return () => window.removeEventListener('resize', resize);
  }, []);
  const isCurrent = useCallback(
    (candidate: string) => candidate === account && (stillCurrent?.(candidate) ?? true),
    [account, stillCurrent],
  );
  const resetAll = useCallback(() => {
    if (account !== null && isCurrent(account)) {
      try {
        window.localStorage.removeItem(STORAGE_PREFIX + account);
      } catch {
        // The in-memory layout still resets if storage is unavailable.
      }
    }
    setRevision((value) => value + 1);
  }, [account, isCurrent]);
  const scope = useMemo(
    () => ({ account, sizeClass: currentSize, revision, isCurrent, resetAll }),
    [account, currentSize, isCurrent, resetAll, revision],
  );
  return <PreferenceContext.Provider value={scope}>{children}</PreferenceContext.Provider>;
}

export function useWorkspacePanelPreferences() {
  return useContext(PreferenceContext);
}

function storage(account: string): Record<string, unknown> {
  try {
    const data: unknown = JSON.parse(window.localStorage.getItem(STORAGE_PREFIX + account) ?? '{}');
    return typeof data === 'object' && data !== null && !Array.isArray(data)
      ? (data as Record<string, unknown>)
      : {};
  } catch {
    return {};
  }
}

function dimension(value: unknown) {
  if (typeof value !== 'number' || !Number.isFinite(value) || value <= 0 || value > 10000) return;
  return Math.round(value);
}

function load(account: string | null, key: string): PanelOptions {
  if (account === null) return {};
  const value = storage(account)[key];
  if (value === null || typeof value !== 'object') return {};
  const entry = value as Record<string, unknown>;
  return {
    width: dimension(entry.width),
    height: dimension(entry.height),
    hidden: entry.hidden === true,
  };
}

export function usePanelOptions(workspace: string, panel: string) {
  const { account, sizeClass, revision, isCurrent } = useWorkspacePanelPreferences();
  const key = JSON.stringify([workspace, panel, sizeClass]);
  const [local, setLocal] = useState<{ identity: string; options: PanelOptions }>();
  const saved = useMemo(
    () => ({ identity: JSON.stringify([account, key, revision]), options: load(account, key) }),
    [account, key, revision],
  );
  const { identity } = saved;
  const options = local?.identity === identity ? local.options : saved.options;
  function commit(next: PanelOptions) {
    if (account !== null && !isCurrent(account)) return;
    setLocal({ identity, options: next });
    if (account !== null) {
      try {
        const values = storage(account);
        if (Object.keys(next).length === 0) delete values[key];
        else values[key] = next;
        window.localStorage.setItem(STORAGE_PREFIX + account, JSON.stringify(values));
      } catch {
        // Panel controls keep working when browser persistence is unavailable.
      }
    }
  }
  return { options, commit, identity, sizeClass };
}
