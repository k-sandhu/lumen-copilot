/**
 * `/audit` — the standalone audit-log page (#86). Auth-gated by the shared
 * `RouteGuard`, then role-gated by `RequireCapability('audit.view')` (#363): a
 * `member` who deep-links here gets one forbidden page — the audit panel never
 * mounts and no audit request is sent — and nothing privileged renders while
 * `/auth/me` is loading. The api/ boundary's 403 (INV-5) remains the real
 * enforcement; the panel keeps its 403 state for a role revoked mid-session.
 * Reuses the shared `PageChrome` (back-to-app + theme toggle) so the slice owns
 * only its own files (ADR-0008 §1) and never edits `routes/`.
 */
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { PageChrome } from '@/components/PageChrome';
import { RequireCapability, RouteGuard } from '@/features/auth';
import { AuditPanel } from './AuditPanel';

export function AuditPage() {
  return (
    <RouteGuard>
      <RequireCapability
        capability="audit.view"
        resourceLabel="the audit log"
        allowedLabel="admin and security roles"
      >
        <PageChrome title="Audit log">
          <ErrorBoundary label="Audit log">
            <AuditPanel />
          </ErrorBoundary>
        </PageChrome>
      </RequireCapability>
    </RouteGuard>
  );
}
