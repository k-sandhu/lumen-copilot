import { useState } from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { WorkspacePanel } from './WorkspacePanel';
import { WorkspaceDrawer } from './WorkspaceDrawer';
import {
  WorkspacePanelPreferences,
  useWorkspacePanelPreferences,
} from './WorkspacePanelPreferences';

function ResetAll() {
  const { resetAll } = useWorkspacePanelPreferences();
  return <button onClick={resetAll}>Reset panel layouts</button>;
}

function Fixture({
  account = 'account-a',
  workspace = 'chat',
}: {
  account?: string;
  workspace?: string;
}) {
  return (
    <WorkspacePanelPreferences account={account}>
      <ResetAll />
      <WorkspacePanel
        workspace={workspace}
        panel="history"
        label="History"
        initialWidth={300}
        initialHeight={360}
        clampParentHeight
      >
        <label>
          Unsent note
          <input defaultValue="" />
        </label>
        <button>End of history</button>
      </WorkspacePanel>
    </WorkspacePanelPreferences>
  );
}

function handle(axis: 'width' | 'height') {
  return screen.getByRole('separator', { name: `Resize History ${axis}` });
}

beforeEach(() => {
  localStorage.clear();
});

describe('workspace panel', () => {
  it('resizes one dimension at a time and restores its defaults by keyboard', async () => {
    render(<Fixture />);
    const user = userEvent.setup();
    const width = handle('width');
    const height = handle('height');
    expect(width).toHaveAttribute('aria-orientation', 'vertical');
    expect(height).toHaveAttribute('aria-orientation', 'horizontal');
    width.focus();
    await user.keyboard('{ArrowRight}');
    expect(width).toHaveAttribute('aria-valuenow', '316');
    expect(height).toHaveAttribute('aria-valuenow', '360');
    height.focus();
    await user.keyboard('{Shift>}{ArrowDown}{/Shift}');
    expect(height).toHaveAttribute('aria-valuenow', '424');
    expect(width).toHaveAttribute('aria-valuenow', '316');
    await user.click(screen.getByRole('button', { name: 'Reset History layout' }));
    expect(width).toHaveAttribute('aria-valuenow', '300');
    expect(height).toHaveAttribute('aria-valuenow', '360');
  });

  it('hides the body without discarding work or letting a hidden control receive focus', async () => {
    render(<Fixture />);
    const user = userEvent.setup();
    const note = screen.getByRole('textbox', { name: 'Unsent note' });
    await user.type(note, 'Keep this draft');
    const width = handle('width');
    width.focus();
    await user.keyboard('{Enter}');
    const reopen = screen.getByRole('button', { name: 'Show History' });
    expect(reopen).toHaveFocus();
    expect(reopen).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByRole('textbox', { name: 'Unsent note' })).toBeNull();
    expect(screen.queryByRole('separator')).toBeNull();
    await user.keyboard('{Enter}');
    expect(screen.getByRole('textbox', { name: 'Unsent note' })).toBe(note);
    expect(note).toHaveValue('Keep this draft');
    expect(screen.getByRole('button', { name: 'Hide History' })).toHaveFocus();
  });

  it('isolates saved layout by account, workspace and size class', async () => {
    const width = vi.spyOn(window, 'innerWidth', 'get').mockReturnValue(1440);
    const user = userEvent.setup();
    const view = render(<Fixture />);
    handle('width').focus();
    await user.keyboard('{ArrowRight}');
    await user.click(screen.getByRole('button', { name: 'Hide History' }));
    view.rerender(<Fixture account="account-b" />);
    expect(handle('width')).toHaveAttribute('aria-valuenow', '300');
    view.rerender(<Fixture workspace="search" />);
    expect(handle('width')).toHaveAttribute('aria-valuenow', '300');
    view.rerender(<Fixture />);
    expect(screen.getByRole('button', { name: 'Show History' })).toBeVisible();
    width.mockReturnValue(390);
    act(() => window.dispatchEvent(new Event('resize')));
    expect(handle('width')).toHaveAttribute('aria-valuenow', '300');
    width.mockReturnValue(1440);
    act(() => window.dispatchEvent(new Event('resize')));
    expect(screen.getByRole('button', { name: 'Show History' })).toBeVisible();
    await user.click(screen.getByRole('button', { name: 'Reset panel layouts' }));
    expect(handle('width')).toHaveAttribute('aria-valuenow', '300');
    width.mockRestore();
  });

  it('rejects corrupt or out-of-range saved dimensions', () => {
    localStorage.setItem(
      'lumen:workspace-panels:v1:account-a',
      JSON.stringify({
        [JSON.stringify(['chat', 'history', 'wide'])]: {
          width: -500,
          height: 20000,
          hidden: 'true',
        },
      }),
    );
    render(<Fixture />);
    expect(handle('width')).toHaveAttribute('aria-valuenow', '300');
    expect(handle('height')).toHaveAttribute('aria-valuenow', '360');
    expect(screen.getByRole('textbox', { name: 'Unsent note' })).toBeVisible();
  });

  it('minimizes a drawer and restores its opener and preserved input', async () => {
    function DrawerFixture() {
      const [open, setOpen] = useState(false);
      return (
        <>
          <button onClick={() => setOpen(true)}>Open details</button>
          {open && (
            <WorkspaceDrawer
              workspace="test"
              panel="detail"
              label="Details"
              dialogName="File details"
              onClose={() => setOpen(false)}
            >
              <label>
                Draft
                <input />
              </label>
            </WorkspaceDrawer>
          )}
        </>
      );
    }

    render(<DrawerFixture />);
    const user = userEvent.setup();
    const opener = screen.getByRole('button', { name: 'Open details' });
    await user.click(opener);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Close' })).toHaveFocus());
    const input = screen.getByRole('textbox', { name: 'Draft' });
    await user.type(input, 'Keep this note');
    await user.click(screen.getByRole('button', { name: 'Hide Details' }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(opener).toHaveFocus();
    await user.click(screen.getByRole('button', { name: 'Show Details' }));
    expect(screen.getByRole('dialog', { name: 'File details' })).toBeVisible();
    expect(screen.getByRole('textbox', { name: 'Draft' })).toBe(input);
    expect(input).toHaveValue('Keep this note');
  });

  it('preserves focus moved into the drawer before its requested frame', () => {
    let focusFrame: FrameRequestCallback | undefined;
    const animation = vi.spyOn(window, 'requestAnimationFrame').mockImplementation((callback) => {
      focusFrame = callback;
      return 1;
    });
    try {
      render(
        <WorkspaceDrawer
          workspace="test"
          panel="detail"
          label="Details"
          dialogName="File details"
          onClose={() => {}}
        >
          <label>
            Draft
            <input />
          </label>
        </WorkspaceDrawer>,
      );
      const draft = screen.getByRole('textbox', { name: 'Draft' });
      draft.focus();
      expect(focusFrame).toBeDefined();
      act(() => focusFrame?.(0));
      expect(draft).toHaveFocus();
    } finally {
      animation.mockRestore();
    }
  });
  it('uses a cancelled touch drag only as a transient adjustment', () => {
    vi.stubGlobal(
      'PointerEvent',
      class PointerEvent extends MouseEvent {
        pointerId: number;
        pointerType: string;
        constructor(type: string, init: PointerEventInit = {}) {
          super(type, init);
          this.pointerId = init.pointerId ?? 0;
          this.pointerType = init.pointerType ?? '';
        }
      },
    );
    const view = render(<Fixture />);
    try {
      const width = handle('width');
      fireEvent.pointerDown(width, { pointerId: 3, pointerType: 'touch', clientX: 300 });
      fireEvent.pointerMove(width, { pointerId: 3, pointerType: 'touch', clientX: 460 });
      fireEvent.pointerCancel(width, { pointerId: 3, pointerType: 'touch', clientX: 460 });
      expect(width).toHaveAttribute('aria-valuenow', '300');
      view.unmount();
      render(<Fixture />);
      expect(handle('width')).toHaveAttribute('aria-valuenow', '300');
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('applies saved dimensions within the actual parent bounds', async () => {
    const user = userEvent.setup();
    render(<Fixture />);
    const width = handle('width');
    const panel = width.closest<HTMLElement>('.lc-workspace-panel');
    expect(panel?.parentElement).toBeDefined();
    vi.spyOn(panel!.parentElement!, 'getBoundingClientRect').mockReturnValue({
      x: 0,
      y: 0,
      width: 325,
      height: 315,
      top: 0,
      left: 0,
      right: 325,
      bottom: 315,
      toJSON: () => ({}),
    });
    act(() => window.dispatchEvent(new Event('resize')));
    const body = window.document.getElementById(width.getAttribute('aria-controls')!);
    expect(within(body!).getByRole('textbox')).toBeInTheDocument();
    width.focus();
    await user.keyboard('{End}');
    expect(width).toHaveAttribute('aria-valuenow', '325');
    expect(handle('height')).toHaveAttribute('aria-valuemax', '315');
  });
});
