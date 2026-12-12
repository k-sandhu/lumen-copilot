/**
 * Frontend capability policy (#356, #363). Maps a typed capability to the
 * tenant roles (spec 0004 §2.3, MVP RBAC) that may DISCOVER the matching
 * surface — the nav rail, mobile nav, command palette, and the route itself.
 * This is progressive disclosure only: the backend role gate (`require_roles`,
 * INV-5 → 403) stays the enforcement, so nothing here may GRANT access the
 * server would refuse.
 *
 * Least privilege: unknown (still loading), missing, or malformed roles hold no
 * capability, so a privileged surface never flashes before `/auth/me` lands.
 */
import type { UserRole } from '@/api';

/** Every capability the UI gates on. Add a key here, never a stray role check. */
export type Capability = 'admin.access' | 'audit.view' | 'members.read';

/**
 * Capability → roles. Mirrors the backend gates exactly:
 * - `admin.access` ⇔ `/admin/*` (`require_roles(Role.ADMIN)`).
 * - `audit.view`   ⇔ `GET /audit` (`require_roles(Role.ADMIN, Role.SECURITY)`).
 * - `members.read` ⇔ `GET /admin/members` (`require_roles(Role.ADMIN)`).
 */
export const CAPABILITY_ROLES: Readonly<Record<Capability, readonly UserRole[]>> = {
  'admin.access': ['admin'],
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
