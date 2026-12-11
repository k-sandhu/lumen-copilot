/**
 * Principal-scoped client state (#381): UI state that belongs to the signed-in
 * user (e.g. chat composer drafts) is wiped on every principal transition
 * (login as someone else, logout, session loss) — both the in-memory copy and
 * anything persisted to sessionStorage — so the next user in the same tab never
 * sees it.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  PRINCIPAL_SCOPED_PREFIX,
  principalScopedSessionStorage,
  registerPrincipalScopedReset,
  resetPrincipalScopedState,
} from './principalScopedState';

afterEach(() => {
  sessionStorage.clear();
  vi.restoreAllMocks();
});

describe('principal-scoped state', () => {
  it('runs every registered reset, and stops after unregistering', () => {
    const reset = vi.fn();
    const unregister = registerPrincipalScopedReset(reset);
    resetPrincipalScopedState();
    expect(reset).toHaveBeenCalledTimes(1);
    unregister();
    resetPrincipalScopedState();
    expect(reset).toHaveBeenCalledTimes(1);
  });

  it('wipes only the principal-scoped sessionStorage keys', () => {
    const storage = principalScopedSessionStorage();
    storage.setItem('chat-drafts', '{"x":1}');
    sessionStorage.setItem('unrelated', 'keep');
    expect(sessionStorage.getItem(`${PRINCIPAL_SCOPED_PREFIX}chat-drafts`)).toBe('{"x":1}');
    expect(storage.getItem('chat-drafts')).toBe('{"x":1}');

    resetPrincipalScopedState();

    expect(sessionStorage.getItem(`${PRINCIPAL_SCOPED_PREFIX}chat-drafts`)).toBeNull();
    expect(sessionStorage.getItem('unrelated')).toBe('keep');
  });

  it('wipes storage AFTER the in-memory resets (a reset that re-persists cannot survive)', () => {
    const storage = principalScopedSessionStorage();
    const unregister = registerPrincipalScopedReset(() => storage.setItem('k', 'rewritten'));
    resetPrincipalScopedState();
    expect(storage.getItem('k')).toBeNull();
    unregister();
  });

  it('never throws when storage is full or unavailable', () => {
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('quota', 'QuotaExceededError');
    });
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new DOMException('denied', 'SecurityError');
    });
    const storage = principalScopedSessionStorage();
    expect(() => storage.setItem('k', 'v')).not.toThrow();
    expect(storage.getItem('k')).toBeNull();
  });
});
