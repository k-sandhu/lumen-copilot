import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  AdminTabs,
  DatabaseCatalogPanel,
  DatabaseControlsPanel,
  adminTabIds,
} from '@/features/admin';
import { ScrollArea } from '@/components/ScrollArea';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { Icon } from '@/ui';

const prefix = 'postgresql-management';
const tabs = [
  { id: 'connections', label: 'Connections', icon: 'database' },
  { id: 'controls', label: 'Query controls', icon: 'sliders' },
] as const;

export function PostgresManagement({ register }: { register: boolean }) {
  const [section, setSection] = useState('connections');
  const heading = useRef<HTMLHeadingElement>(null);
  const ids = adminTabIds(prefix, section);

  useEffect(() => {
    if (!register) heading.current?.focus();
  }, [register]);

  return (
    <ScrollArea viewportClassName="px-4 py-5 sm:px-6">
      <div className="mx-auto grid max-w-6xl gap-4">
        <header className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h1 ref={heading} tabIndex={-1} className="text-xl font-semibold">
              Manage PostgreSQL
            </h1>
            <p className="mt-1 text-sm text-foreground-muted">
              Validate connections, curate live views, and manage query access.
            </p>
          </div>
          <Link
            to="/sources"
            className="inline-flex min-h-10 items-center gap-2 rounded-md border border-border px-3 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
          >
            <Icon name="plug" /> Back to Sources
          </Link>
        </header>
        <AdminTabs tabs={[...tabs]} value={section} onChange={setSection} idPrefix={prefix} />
        <div role="tabpanel" id={ids.panel} aria-labelledby={ids.tab} tabIndex={0}>
          {section === 'connections' ? (
            <DatabaseCatalogPanel startRegistration={register} />
          ) : (
            <WorkspacePanel
              workspace="sources"
              panel="postgres-query-controls"
              label="PostgreSQL query controls"
            >
              <DatabaseControlsPanel />
            </WorkspacePanel>
          )}
        </div>
      </div>
    </ScrollArea>
  );
}
