/**
 * Cross-cutting UI state (Zustand) — ONLY genuine client-side state lives here
 * (frontend/AGENTS.md). Server data belongs in TanStack Query, never mirrored
 * into a store. Today: rail-collapsed.
 *
 * Appearance (theme / light-dark-system mode / accent / density) is NOT here: its
 * single source of truth is the appearance engine in `@/ui/theme/appearance`
 * (read via `useAppearance`). This store used to own a second light|dark value
 * persisted under `lumen.theme`, which dueled with the engine's `lumen.mode` and
 * made the rendered mode differ between a session and the next reload (#382).
 */
import { create } from 'zustand';

interface UiState {
  railCollapsed: boolean;
  toggleRail: () => void;
}

export const useUiStore = create<UiState>((set) => ({
  railCollapsed: false,
  toggleRail: () => set((s) => ({ railCollapsed: !s.railCollapsed })),
}));
