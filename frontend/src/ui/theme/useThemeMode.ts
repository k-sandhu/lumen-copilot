/**
 * useThemeMode — the React surface for the kit's light/dark/system mode.
 *
 * A thin view over the shared appearance engine (useAppearance), NOT a second
 * store: it reads and writes the same module-level state that the appearance
 * panel, command palette, and page chrome use, so a mode change here never
 * clobbers the chosen theme/accent/density and every consumer stays in lock-step
 * (#382 — previously this hook kept its own state and stamped
 * [data-theme="aurora"] over the user's theme). While the preference is
 * "system", the engine live-tracks the OS via `prefers-color-scheme`.
 */
import { useAppearance } from './useAppearance';
import type { ResolvedMode, ThemeMode } from './mode';

export interface ThemeModeApi {
  /** The user's preference: light | dark | system. */
  mode: ThemeMode;
  /** The concrete appearance currently applied (system resolved against the OS). */
  resolved: ResolvedMode;
  /** Set the preference; persists + re-applies to <html>. */
  setMode: (mode: ThemeMode) => void;
}

export function useThemeMode(): ThemeModeApi {
  const { mode, resolved, setMode } = useAppearance();
  return { mode, resolved, setMode };
}
