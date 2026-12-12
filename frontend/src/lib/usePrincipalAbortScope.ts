import { useLayoutEffect, useRef } from 'react';
import { registerPrincipalScopedReset } from './principalScopedState';

/** Abort in-flight work on a principal change, resource change, or unmount. */
export function usePrincipalAbortScope(resource?: string) {
  const scope = useRef<AbortController>();
  useLayoutEffect(() => {
    const controller = new AbortController();
    scope.current = controller;
    const unregister = registerPrincipalScopedReset(() => controller.abort());
    return () => {
      unregister();
      controller.abort();
    };
  }, [resource]);
  return scope;
}
