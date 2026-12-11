/**
 * Principal-scoped client state (#381).
 *
 * Some UI state belongs to the signed-in user rather than to the tab — today the
 * chat composer drafts. It must not outlive the principal: every principal
 * transition (logout, session loss, signing in as someone else) wipes it, both
 * in memory and in sessionStorage, before the next principal renders. The auth
 * boundary (`features/auth` `transitionPrincipal`) calls
 * {@link resetPrincipalScopedState}; features register their in-memory resets
 * and persist through {@link principalScopedSessionStorage}, so auth never has
 * to know which features hold such state.
 *
 * sessionStorage (not localStorage): tab-scoped and gone when the tab closes.
 * Credentials never go here — the access token stays in memory (`api/token.ts`).
 */
import type { StateStorage } from 'zustand/middleware';

/** Every principal-scoped sessionStorage key starts with this. */
export const PRINCIPAL_SCOPED_PREFIX = 'lumen:principal:';

type Reset = () => void;

const resets = new Set<Reset>();

/** Register an in-memory reset for a principal transition; returns an unregister. */
export function registerPrincipalScopedReset(reset: Reset): () => void {
  resets.add(reset);
  return () => {
    resets.delete(reset);
  };
}

function session(): Storage | null {
  try {
    return typeof sessionStorage === 'undefined' ? null : sessionStorage;
  } catch {
    return null; // access itself can throw (storage disabled / sandboxed frame)
  }
}

/**
 * Wipe all principal-scoped state: the registered in-memory resets first, then
 * every prefixed sessionStorage key — so a reset whose store re-persists on
 * write cannot leave anything behind.
 */
export function resetPrincipalScopedState(): void {
  for (const reset of [...resets]) reset();
  const storage = session();
  if (!storage) return;
  try {
    const keys: string[] = [];
    for (let i = 0; i < storage.length; i += 1) {
      const key = storage.key(i);
      if (key?.startsWith(PRINCIPAL_SCOPED_PREFIX)) keys.push(key);
    }
    for (const key of keys) storage.removeItem(key);
  } catch {
    // Storage unavailable: nothing was persisted there either.
  }
}

/**
 * A zustand `persist` storage over sessionStorage under the principal-scoped
 * prefix. Never throws: a full or unavailable storage degrades to in-memory
 * only (a quota error must not break typing in the composer).
 */
export function principalScopedSessionStorage(): StateStorage {
  return {
    getItem: (name) => {
      try {
        return session()?.getItem(PRINCIPAL_SCOPED_PREFIX + name) ?? null;
      } catch {
        return null;
      }
    },
    setItem: (name, value) => {
      try {
        session()?.setItem(PRINCIPAL_SCOPED_PREFIX + name, value);
      } catch {
        // Quota exceeded / storage disabled — keep the in-memory copy only.
      }
    },
    removeItem: (name) => {
      try {
        session()?.removeItem(PRINCIPAL_SCOPED_PREFIX + name);
      } catch {
        // ignore
      }
    },
  };
}
