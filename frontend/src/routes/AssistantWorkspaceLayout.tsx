import {
  Suspense,
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type ComponentType,
  type ReactNode,
} from 'react';
import { WorkspacePanel } from '@/components/workspacePanels/WorkspacePanel';
import { ErrorBoundary } from '@/components/ErrorBoundary';
import { useFocusTrap } from '@/lib/useFocusTrap';
import { Icon } from '@/ui';
import { RouteFallback } from './RouteFallback';
import { useShellModal } from './shell/ShellContext';
import { useWorkspaceNarrow } from './useWorkspaceNarrow';
import './assistantWorkspace.css';

export interface AssistantTaskPaneProps {
  active: boolean;
}

export function AssistantWorkspaceLayout({
  children,
  Tasks,
}: {
  children: ReactNode;
  Tasks: ComponentType<AssistantTaskPaneProps>;
}) {
  const narrow = useWorkspaceNarrow();
  const { shellModalOpen, setTaskSheetActive } = useShellModal();
  const panelId = useId();
  const opener = useRef<HTMLButtonElement>(null);
  const close = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLElement | null>(null);
  const [visited, setVisited] = useState(false);
  const [open, setOpen] = useState(false);
  const [minimized, setMinimized] = useState(false);
  const suspended = narrow && shellModalOpen;
  const active = open && !minimized;
  const modal = narrow && active && !suspended;

  useLayoutEffect(() => {
    if (!modal) return;
    setTaskSheetActive(true);
    return () => setTaskSheetActive(false);
  }, [modal, setTaskSheetActive]);

  const bindBody = useCallback((element: HTMLDivElement | null) => {
    panel.current = element?.closest<HTMLElement>('.lc-workspace-panel') ?? null;
  }, []);
  const dismiss = useCallback(() => {
    setOpen(false);
    opener.current?.focus();
  }, []);
  useFocusTrap(modal, panel, dismiss, { initialFocus: close, restoreFocus: opener });
  useEffect(() => {
    if (open && !narrow) close.current?.focus();
  }, [open, narrow]);

  function toggle() {
    if (open) dismiss();
    else {
      setVisited(true);
      setOpen(true);
    }
  }

  return (
    <div className="lc-assistant-workspace">
      <div className="lc-assistant-workspace__tools">
        <button
          ref={opener}
          type="button"
          className="lc-assistant-workspace__action"
          aria-expanded={open}
          aria-controls={visited ? panelId : undefined}
          aria-label={open ? 'Close Tasks beside Assistant' : 'Open Tasks beside Assistant'}
          onClick={toggle}
        >
          <Icon name="check" /> Tasks
        </button>
      </div>
      <div className="lc-assistant-workspace__body">
        <div
          className="lc-assistant-conversation"
          hidden={modal}
          data-task-open={active && !suspended}
        >
          {children}
        </div>
        {modal && (
          <button
            className="lc-assistant-task-scrim"
            type="button"
            aria-hidden="true"
            tabIndex={-1}
            aria-label="Dismiss task editor"
            onClick={dismiss}
          />
        )}
        {visited && (
          <WorkspacePanel
            as="aside"
            workspace="assistant"
            panel="tasks"
            label="Tasks beside Assistant"
            id={panelId}
            aria-label="Tasks beside Assistant"
            role={modal ? 'dialog' : 'complementary'}
            aria-modal={modal || undefined}
            widthEdge="start"
            maxWideWidth={0.6}
            clampParentHeight={!narrow}
            reveal
            hidden={!open || suspended}
            className="lc-assistant-task-panel lc-workspace-panel--fill"
            data-mobile-modal={modal}
            onVisibilityChange={setMinimized}
            toolbar={
              <button
                type="button"
                ref={close}
                aria-label="Close Tasks beside Assistant"
                onClick={dismiss}
              >
                <Icon name="x" />
              </button>
            }
          >
            <div ref={bindBody} className="lc-assistant-task-content">
              <ErrorBoundary label="Tasks">
                <Suspense fallback={<RouteFallback label="Tasks" />}>
                  <Tasks active={active} />
                </Suspense>
              </ErrorBoundary>
            </div>
          </WorkspacePanel>
        )}
      </div>
    </div>
  );
}
