/**
 * Lazy-loaded shell command palette wrapper (#914) — keeps both the palette UI
 * (`@/ui/CommandPalette`) and shell command assembly (`useShellCommands`) out of
 * the entry chunk until the user first opens the palette via ⌘/Ctrl-K or the
 * omni bar.
 */
import { CommandPalette } from '@/ui/CommandPalette';
import { useShellCommands } from './useShellCommands';

export interface ShellCommandPaletteProps {
  open: boolean;
  onClose: () => void;
  onNavigate: (destination: string) => void;
}

export function ShellCommandPalette({ open, onClose, onNavigate }: ShellCommandPaletteProps) {
  const commands = useShellCommands(onNavigate);
  return (
    <CommandPalette open={open} onClose={onClose} items={commands} placeholder="Search commands…" />
  );
}
