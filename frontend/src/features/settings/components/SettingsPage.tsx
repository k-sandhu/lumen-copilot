/**
 * `/settings` — the user settings page: an expanded version of the top-right account
 * popover. Three self-contained sections, each owning its own loading / empty / error
 * / saving states (frontend/AGENTS.md: every state, not just success):
 *
 *   1. Default model     — reuses the preferences slice's `DefaultModelSetting`.
 *   2. Custom instructions — a per-user preamble prepended to the chat system prompt.
 *   3. Profile picture     — the per-user avatar shown in the shell.
 *
 * The page nests inside the shell-aware PageChrome, so the top bar / nav / account
 * menu / theme are the SHELL's; this file refines CONTENT only. The body scrolls
 * independently of the pinned shell chrome (ScrollArea), and each section reads/writes
 * authenticated, caller-scoped data through the api/ boundary; a 401 (INV-4) surfaces
 * as an actionable per-section error rather than a blank screen.
 */
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { PageChrome } from '@/components/PageChrome';
import { ScrollArea } from '@/components/ScrollArea';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { Icon } from '@/ui';
import { useAccountImage } from '@/api/useAccountImage';
import { useCurrentUser } from '@/features/auth';
import { DefaultModelSetting } from '@/features/preferences';
import { CustomInstructionsSetting } from './CustomInstructionsSetting';
import { AvatarSetting } from './AvatarSetting';

function accountInitials(email: string | undefined): string {
  if (!email) return '··';
  const local = email.split('@')[0] || email;
  const parts = local.split(/[.\-_]/).filter(Boolean);
  const letters =
    parts.length >= 2 ? `${parts[0]?.[0] ?? ''}${parts[1]?.[0] ?? ''}` : local.slice(0, 2);
  return letters.toUpperCase() || '··';
}

function AccountOverviewCard() {
  const me = useCurrentUser();
  const avatarSrc = useAccountImage(me.data?.avatar_url ?? null);

  if (me.isLoading) {
    return (
      <section
        aria-label="Account overview"
        role="status"
        aria-busy="true"
        className="lc-surface-card flex items-center gap-4 p-5"
      >
        <span className="sr-only">Loading account overview…</span>
        <div
          className="lc-skeleton shrink-0"
          style={{ width: 48, height: 48, borderRadius: 999 }}
          aria-hidden="true"
        />
        <div className="min-w-0 grow space-y-2" aria-hidden="true">
          <div className="lc-skeleton" style={{ width: '38%', height: 16 }} />
          <div className="lc-skeleton" style={{ width: '26%', height: 12 }} />
        </div>
      </section>
    );
  }

  if (me.isError || !me.data) {
    return null;
  }

  const user = me.data;
  const roles = Array.isArray(user.roles) ? user.roles : [];

  return (
    <section
      aria-label="Account overview"
      className="lc-surface-card flex flex-wrap items-center justify-between gap-4 p-5"
    >
      <div className="flex min-w-0 items-center gap-4">
        <div
          aria-hidden="true"
          className="grid h-12 w-12 shrink-0 place-items-center overflow-hidden rounded-full border border-[var(--accent-line)] bg-[var(--accent-weak)] text-sm font-semibold leading-none tracking-tight text-[var(--accent-strong)]"
        >
          {avatarSrc ? (
            <img src={avatarSrc} alt="" className="h-full w-full object-cover" />
          ) : (
            <span>{accountInitials(user.email)}</span>
          )}
        </div>
        <div className="min-w-0">
          <div className="truncate text-base font-semibold tracking-tight text-foreground">
            {user.email}
          </div>
          <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-foreground-muted">
            <span className="inline-flex items-center gap-1.5 rounded-full border border-border bg-surface-muted px-2.5 py-0.5 font-medium text-foreground">
              <Icon name="shield-check" className="!h-3 !w-3 text-accent" />
              {user.tenant_name}
            </span>
            {roles.map((role) => (
              <span key={role} className="lc-badge capitalize">
                {role}
              </span>
            ))}
          </div>
        </div>
      </div>
    </section>
  );
}

export function SettingsPage() {
  return (
    <PageChrome title="Settings">
      <div className="flex h-full min-h-0 flex-col">
        <header className="lc-page-header">
          <div className="lc-page-header__inner mx-auto max-w-4xl">
            <div className="min-w-0">
              <span className="lc-page-header__eyebrow">Account</span>
              <h1 className="lc-page-header__title">Settings</h1>
              <p className="lc-page-header__sub">
                Your account preferences — synced across your devices.
              </p>
            </div>
          </div>
        </header>

        <div className="min-h-0 flex-1">
          <ScrollArea viewportClassName="px-6 py-6">
            <div className="mx-auto flex max-w-4xl flex-col gap-6">
              <AccountOverviewCard />

              <WorkspacePanel
                workspace="settings"
                panel="model"
                label="Default model"
                aria-labelledby="settings-model-heading"
                className="lc-surface-card overflow-hidden"
              >
                <header className="border-b border-border px-5 py-4">
                  <h2 id="settings-model-heading" className="text-sm font-semibold text-foreground">
                    Default model
                  </h2>
                  <p className="mt-0.5 text-xs text-foreground-muted">
                    Per-turn model choice is still available in chat.
                  </p>
                </header>
                <div className="p-5 [&_.lc-aps__label]:hidden [&_.lc-aps__section]:!p-0 [&_select]:min-h-[36px] [&_select]:w-full [&_select]:max-w-sm [&_select]:rounded-md [&_select]:border [&_select]:border-border [&_select]:bg-surface [&_select]:px-3 [&_select]:py-1.5 [&_select]:text-sm [&_select]:text-foreground [&_select]:shadow-sm [&_select]:transition-colors [&_select]:hover:border-[var(--border-strong)] [&_select]:focus-visible:outline-none [&_select]:focus-visible:ring-2 [&_select]:focus-visible:ring-accent">
                  <ErrorBoundary label="Default model">
                    <DefaultModelSetting />
                  </ErrorBoundary>
                </div>
              </WorkspacePanel>

              <WorkspacePanel
                workspace="settings"
                panel="instructions"
                label="Custom instructions"
                className="lc-surface-card overflow-hidden"
              >
                <ErrorBoundary label="Custom instructions">
                  <CustomInstructionsSetting />
                </ErrorBoundary>
              </WorkspacePanel>

              <WorkspacePanel
                workspace="settings"
                panel="avatar"
                label="Profile picture"
                className="lc-surface-card overflow-hidden"
              >
                <ErrorBoundary label="Profile picture">
                  <AvatarSetting />
                </ErrorBoundary>
              </WorkspacePanel>
            </div>
          </ScrollArea>
        </div>
      </div>
    </PageChrome>
  );
}
