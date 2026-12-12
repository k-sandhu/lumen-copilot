/**
 * Frontend capability policy (#363; the seam #356 generalises). Maps a typed
 * capability to the tenant roles (spec 0004 §2.3, MVP RBAC) that may DISCOVER
 * the matching surface — the nav rail, the command palette, and the route
 * itself. This is progressive disclosure only: the backend role gate
 * (`require_roles`, INV-5 → 403) stays the enforcement, so nothing here may
 * GRANT access the server would refuse.
 *
 * Least privilege: unknown (still loading), missing, or malformed roles hold no
 * capability, so a privileged surface never flashes before `/auth/me` lands.
 */
import type { UserRole } from '@/api';

/** Every capability the UI gates on. Add a key here, never a stray role check. */
export type Capability = 'audit.view' | 'members.read';

/**
 * Capability → roles. Mirrors the backend gates exactly:
 * `audit.view` ⇔ `GET /audit` (`require_roles(Role.ADMIN, Role.SECURITY)`).
 */
export const CAPABILITY_ROLES: Readonly<Record<Capability, readonly UserRole[]>> = {
  'audit.view': ['admin', 'security'],
  'members.read': ['admin'],
};

/** True only when `roles` is a real array holding a role that grants `capability`. */
export function hasCapability(
  roles: readonly string[] | null | undefined,
  capability: Capability,
): boolean {
  if (!Array.isArray(roles)) return false;
  const allowed: readonly string[] = CAPABILITY_ROLES[capability];
  return roles.some((role) => allowed.includes(role));
}
