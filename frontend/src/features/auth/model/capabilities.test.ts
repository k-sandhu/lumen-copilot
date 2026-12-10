/**
 * Frontend capability policy (#363): which tenant roles may DISCOVER a
 * privileged surface. Progressive disclosure only — the backend 403 (INV-5)
 * stays the enforcement. Unknown / malformed roles are least-privileged.
 */
import { describe, it, expect } from 'vitest';
import { CAPABILITY_ROLES, hasCapability } from './capabilities';

describe('hasCapability', () => {
  it('grants audit.view to exactly the admin and security roles (spec 0004 §2.3)', () => {
    expect([...CAPABILITY_ROLES['audit.view']].sort()).toEqual(['admin', 'security']);
    expect(hasCapability(['admin'], 'audit.view')).toBe(true);
    expect(hasCapability(['security'], 'audit.view')).toBe(true);
    expect(hasCapability(['member', 'security'], 'audit.view')).toBe(true);
  });

  it('denies a member', () => {
    expect(hasCapability(['member'], 'audit.view')).toBe(false);
    expect(hasCapability([], 'audit.view')).toBe(false);
  });

  it('is least-privileged for unknown or malformed roles', () => {
    expect(hasCapability(null, 'audit.view')).toBe(false);
    expect(hasCapability(undefined, 'audit.view')).toBe(false);
    expect(hasCapability('admin' as unknown as string[], 'audit.view')).toBe(false);
    expect(hasCapability(['ADMIN', 'root'], 'audit.view')).toBe(false);
  });
});
