import { useRef, useState, type ReactNode } from 'react';
import { useFocusTrap } from '@/lib/useFocusTrap';
import { Icon } from '@/ui/Icon';
import { WorkspacePanel } from './WorkspacePanel';

interface WorkspaceDrawerProps {
  workspace: string;
  panel: string;
  label: string;
  dialogName: string;
  closeLabel?: string;
  backdropLabel?: string;
  focusContainer?: boolean;
  initialWidth?: number;
  onClose: () => void;
  children: ReactNode;
}

export function WorkspaceDrawer({
  workspace,
  panel,
  label,
  dialogName,
  closeLabel = 'Close',
  backdropLabel,
  focusContainer = false,
  initialWidth = 544,
  onClose,
  children,
}: WorkspaceDrawerProps) {
  const [minimized, setMinimized] = useState(false);
  const overlay = useRef<HTMLDivElement>(null);
  const close = useRef<HTMLButtonElement>(null);
  useFocusTrap(!minimized, overlay, onClose, { initialFocus: focusContainer ? overlay : close });

  return (
    <div
      ref={overlay}
      tabIndex={-1}
      className="lc-workspace-drawer"
      data-minimized={minimized}
      role={minimized ? undefined : 'dialog'}
      aria-modal={minimized ? undefined : true}
      aria-label={minimized ? undefined : dialogName}
      onClick={(event) => {
        if (!minimized && event.target === event.currentTarget) onClose();
      }}
    >
      {!minimized && backdropLabel && (
        <button
          type="button"
          tabIndex={-1}
          className="lc-workspace-drawer__backdrop"
          aria-label={backdropLabel}
          onClick={onClose}
        />
      )}
      <WorkspacePanel
        workspace={workspace}
        panel={panel}
        label={label}
        initialWidth={initialWidth}
        clampParentHeight
        widthEdge="start"
        className="lc-workspace-panel--drawer"
        onVisibilityChange={setMinimized}
        toolbar={
          <button
            type="button"
            ref={close}
            aria-label={closeLabel}
            title={closeLabel}
            onClick={onClose}
          >
            <Icon name="x" />
          </button>
        }
      >
        {children}
      </WorkspacePanel>
    </div>
  );
}
