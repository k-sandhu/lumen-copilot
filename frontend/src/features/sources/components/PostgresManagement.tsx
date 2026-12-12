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
    <div className="flex h-full min-h-0 flex-col">
      <header className="lc-page-header">
        <div className="lc-page-header__inner mx-auto max-w-6xl">
          <div className="min-w-0">
            <h1 ref={heading} tabIndex={-1} className="lc-page-header__title">
              Manage PostgreSQL
            </h1>
            <p className="lc-page-header__sub">
              Validate connections, curate live views, and manage query access.
            </p>
          </div>
          <div className="lc-page-header__actions">
            <Link to="/sources" className="lc-btn-secondary">
              <Icon name="plug" aria-hidden="true" /> Back to Sources
            </Link>
          </div>
        </div>
      </header>
      <div className="min-h-0 flex-1">
        <ScrollArea viewportClassName="px-4 py-5 sm:px-6">
          <div className="mx-auto grid max-w-6xl gap-4">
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
      </div>
    </div>
  );
}
