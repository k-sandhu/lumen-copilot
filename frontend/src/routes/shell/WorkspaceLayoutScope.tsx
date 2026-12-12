import { useCallback, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { WorkspacePanelPreferences } from '@/components/workspacePanels/WorkspacePanelPreferences';
import { useCurrentUser } from '@/features/auth';
import { registerPrincipalScopedReset } from '@/lib/principalScopedState';

function LayoutAccount({ publish }: { publish: (account: string | null) => void }) {
  const me = useCurrentUser();
  const account = me.isSuccess ? JSON.stringify([me.data.tenant_id, me.data.id]) : null;
  useLayoutEffect(() => publish(account), [account, publish]);
  return null;
}

export function WorkspaceLayoutScope({ children }: { children: ReactNode }) {
  const active = useRef<string | null>(null);
  const [account, setAccount] = useState<string | null>(null);
  const [generation, setGeneration] = useState(0);
  const publish = useCallback((next: string | null) => {
    active.current = next;
    setAccount(next);
  }, []);
  const stillCurrent = useCallback((expected: string) => active.current === expected, []);

  // Reattach only the identity query after the auth boundary clears its cache.
  // The workspace and its current work remain mounted when the panel scope changes.
  useLayoutEffect(
    () =>
      registerPrincipalScopedReset(() => {
        publish(null);
        setGeneration((previous) => previous + 1);
      }),
    [publish],
  );

  return (
    <WorkspacePanelPreferences account={account} stillCurrent={stillCurrent}>
      <LayoutAccount key={generation} publish={publish} />
      {children}
    </WorkspacePanelPreferences>
  );
}
