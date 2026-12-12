import { useLayoutEffect, useState } from 'react';
import { registerPrincipalScopedReset } from './principalScopedState';

/** Remount a routed subtree when authentication changes without a navigation. */
export function usePrincipalScopeKey() {
  const [key, setKey] = useState(0);
  useLayoutEffect(() => registerPrincipalScopedReset(() => setKey((current) => current + 1)), []);
  return key;
}
