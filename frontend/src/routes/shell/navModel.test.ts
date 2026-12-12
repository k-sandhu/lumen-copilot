/**
 * Shell nav model (issue #110) — proves the path→group grouping the shell OWNS:
 * the two groups in order, dev pages excluded, labels resolved from the
 * discovered nav, and a path with no backing route flagged unavailable ("Soon").
 */
import { describe, it, expect } from 'vitest';
import { buildRailGroups, RAIL_GROUPS, RAIL_PATHS } from './navModel';
import { featureNavItems } from '../discovery';

const DISCOVERED_NAV = [
  { to: '/search', label: 'Search' },
  { to: '/documents', label: 'Documents' },
  { to: '/assistants', label: 'Assistants' },
  { to: '/schedules', label: 'Schedules' },
  { to: '/runs', label: 'Run history' },
  { to: '/tasks', label: 'Tasks' },
  { to: '/artifacts', label: 'Artifacts' },
  { to: '/databases', label: 'Databases' },
  { to: '/mcp-servers', label: 'MCP servers' },
  { to: '/audit', label: 'Audit log' },
  { to: '/admin', label: 'Admin' },
  // dev-page nav entries that MUST NOT leak into the rail
  { to: '/docs', label: 'Documentation' },
  { to: '/features', label: 'Features built' },
];

const DISCOVERED_ROUTES = [
  { path: '/' },
  { path: '/chat' },
  { path: '/search' },
  { path: '/documents' },
  { path: '/assistants' },
  { path: '/schedules' },
  { path: '/runs' },
  { path: '/tasks' },
  { path: '/artifacts' },
  { path: '/databases' },
  { path: '/mcp-servers' },
  { path: '/audit' },
  { path: '/admin' },
  { path: '/docs/*' },
  { path: '/features' },
  // note: no /sources route — it should render disabled
];

const ADMIN = ['admin'] as const;

describe('buildRailGroups', () => {
  it('renders exactly the two groups, in order', () => {
    const groups = buildRailGroups(DISCOVERED_NAV, DISCOVERED_ROUTES, ADMIN);
    expect(groups.map((g) => g.label)).toEqual([...RAIL_GROUPS]);
  });

  it('groups the workspace and administration navigation, leaving the database editor as a deep link', () => {
    const groups = buildRailGroups(DISCOVERED_NAV, DISCOVERED_ROUTES, ADMIN);
    const workspace = groups.find((g) => g.label === 'Workspace');
    const admin = groups.find((g) => g.label === 'Administration');
    expect(workspace?.links.map((l) => l.to)).toEqual([
      '/',
      '/chat',
      '/search',
      '/documents',
      '/assistants',
      '/schedules',
      '/runs',
      '/tasks',
      '/artifacts',
    ]);
    expect(admin?.links.map((l) => l.to)).toEqual(['/sources', '/mcp-servers', '/audit', '/admin']);
    expect(RAIL_PATHS.has('/databases')).toBe(false);
  });

  it('excludes the developer pages (/docs, /features) from the rail', () => {
    const groups = buildRailGroups(DISCOVERED_NAV, DISCOVERED_ROUTES, ADMIN);
    const allTargets = groups.flatMap((g) => g.links.map((l) => l.to));
    expect(allTargets).not.toContain('/docs');
    expect(allTargets).not.toContain('/features');
    expect(RAIL_PATHS.has('/docs')).toBe(false);
    expect(RAIL_PATHS.has('/features')).toBe(false);
  });

  it('resolves labels from the discovered nav, falling back to the shell default', () => {
    const groups = buildRailGroups(DISCOVERED_NAV, DISCOVERED_ROUTES, ADMIN);
    const links = groups.flatMap((g) => g.links);
    // resolved from discovery
    expect(links.find((l) => l.to === '/audit')?.label).toBe('Audit log');
    expect(links.find((l) => l.to === '/runs')?.label).toBe('Run history');
    expect(links.find((l) => l.to === '/mcp-servers')?.label).toBe('MCP servers');
    // Fallbacks for destinations with no supplied nav metadata in this fixture.
    expect(links.find((l) => l.to === '/')?.label).toBe('Home');
    expect(links.find((l) => l.to === '/chat')?.label).toBe('Assistant');
    expect(links.find((l) => l.to === '/sources')?.label).toBe('Sources');
  });

  it('flags a path with no backing route as unavailable (Sources, pending #20/#27)', () => {
    const groups = buildRailGroups(DISCOVERED_NAV, DISCOVERED_ROUTES, ADMIN);
    const links = groups.flatMap((g) => g.links);
    expect(links.find((l) => l.to === '/sources')?.available).toBe(false);
    // every real screen is available
    expect(links.find((l) => l.to === '/audit')?.available).toBe(true);
    expect(links.find((l) => l.to === '/')?.available).toBe(true);
  });

  it('treats a splat route (/docs/*) as backing its root for availability', () => {
    // /admin is backed by an exact route; confirm the splat-normalization path too
    const groups = buildRailGroups(DISCOVERED_NAV, [{ path: '/admin/*' }], ADMIN);
    const admin = groups.flatMap((g) => g.links).find((l) => l.to === '/admin');
    expect(admin?.available).toBe(true);
  });
});

describe('capability-gated rail items (#363)', () => {
  const targets = (roles: readonly string[] | null | undefined): string[] =>
    buildRailGroups(DISCOVERED_NAV, DISCOVERED_ROUTES, roles).flatMap((g) =>
      g.links.map((l) => l.to),
    );

  it('omits Audit log for a member', () => {
    expect(targets(['member'])).not.toContain('/audit');
    // Ungated screens are unaffected.
    expect(targets(['member'])).toContain('/search');
  });

  it('omits Audit log while the principal is unknown (least privilege, no flash)', () => {
    expect(targets(null)).not.toContain('/audit');
    expect(targets(undefined)).not.toContain('/audit');
  });

  it.each([['admin'], ['security']])('shows Audit log for %s', (role) => {
    expect(targets([role])).toContain('/audit');
  });

  it.each([['member'], ['security']])('omits Admin for %s (#356)', (role) => {
    expect(targets([role])).not.toContain('/admin');
  });

  it('omits Admin while the principal is unknown (least privilege, no flash, #356)', () => {
    expect(targets(null)).not.toContain('/admin');
    expect(targets(undefined)).not.toContain('/admin');
  });

  it('shows Admin for admin and multi-role admin principals (#356)', () => {
    expect(targets(['admin'])).toContain('/admin');
    expect(targets(['member', 'admin'])).toContain('/admin');
  });
});

/**
 * The mechanism that keeps #374 fixed (root AGENTS.md "prose ↔ mechanism"):
 * items not listed in the shell map are excluded from the rail AND the ⌘K
 * palette by construction, so a feature that ships a `nav.ts` without a
 * matching RAIL_ITEMS entry would be invisible. This invariant runs against
 * the REAL discovered manifests — adding a user-facing feature without a rail
 * entry fails CI here instead of silently shipping an unreachable screen.
 */
describe('rail coverage invariant (#374)', () => {
  // Pages deliberately NOT in the rail. Each entry names its actual anchor —
  // adding a path here is a conscious decision that the screen is reachable
  // some other way (or is developer-only), never an accident.
  const NON_RAIL_PAGES = new Set([
    '/docs', // developer page (dev builds only)
    '/features', // developer page (dev builds only)
    '/settings', // anchored in the account menu popover (#373), like every peer product
  ]);

  it('every discovered user-facing nav item has a rail entry', () => {
    expect(featureNavItems.length).toBeGreaterThan(0); // discovery actually ran
    for (const item of featureNavItems) {
      if (NON_RAIL_PAGES.has(item.to)) continue;
      expect(
        RAIL_PATHS.has(item.to),
        `feature nav "${item.label}" (${item.to}) has no RAIL_ITEMS entry — it would be ` +
          `unreachable from the rail and the palette (#374). Add it to navModel.ts, or to ` +
          `NON_RAIL_PAGES here if it is deliberately developer-only.`,
      ).toBe(true);
    }
  });
});
