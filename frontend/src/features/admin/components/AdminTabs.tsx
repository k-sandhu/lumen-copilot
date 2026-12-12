/**
 * AdminTabs — the segmented tab bar for the admin console (#122, #594). A purely
 * navigational control: it switches which governance panel is visible. It mutates
 * NO server state — selecting a tab is local UI state only. Unavailable surfaces
 * remain selectable so admins and assistive technology can read why no controls
 * are offered, while clearly showing their unavailable status in the tab list.
 *
 * A11y: a proper WAI-ARIA tablist. Each tab is a `role="tab"` button carrying
 * `aria-selected` and `aria-controls`; arrow keys move between tabs (roving
 * tabindex) and the active tab is the only one in the tab order. Panels wired by
 * the caller carry `role="tabpanel"` + the matching `aria-labelledby`.
 */
import { useCallback, useId, useRef } from 'react';
import { Icon, type IconName } from '@/ui';
import { cn } from '@/lib/cn';
import { adminTabIds } from './tabIds';

export interface AdminTab {
  id: string;
  label: string;
  icon: IconName;
  /** True when the backing policy/API is not available in this build (#594). */
  unavailable?: boolean;
}

interface AdminTabsProps {
  tabs: AdminTab[];
  /** The currently selected tab id. */
  value: string;
  onChange: (id: string) => void;
  /** Stable id prefix so tab/panel `aria-*` wiring is deterministic. */
  idPrefix: string;
}

export function AdminTabs({ tabs, value, onChange, idPrefix }: AdminTabsProps) {
  // A fallback prefix if a caller forgets to pass one (keeps ids unique per mount).
  const fallback = useId();
  const prefix = idPrefix || fallback;
  const refs = useRef<Array<HTMLButtonElement | null>>([]);

  const focusTab = useCallback(
    (index: number) => {
      const next = (index + tabs.length) % tabs.length;
      const target = tabs[next];
      if (!target) return;
      onChange(target.id);
      refs.current[next]?.focus();
    },
    [onChange, tabs],
  );

  const onKeyDown = useCallback(
    (event: React.KeyboardEvent, index: number) => {
      switch (event.key) {
        case 'ArrowRight':
        case 'ArrowDown':
          event.preventDefault();
          focusTab(index + 1);
          break;
        case 'ArrowLeft':
        case 'ArrowUp':
          event.preventDefault();
          focusTab(index - 1);
          break;
        case 'Home':
          event.preventDefault();
          focusTab(0);
          break;
        case 'End':
          event.preventDefault();
          focusTab(tabs.length - 1);
          break;
        default:
          break;
      }
    },
    [focusTab, tabs.length],
  );

  return (
    <div
      role="tablist"
      aria-label="Admin sections"
      className="lc-surface-card flex gap-1 overflow-x-auto p-1.5 lg:sticky lg:top-0 lg:flex-col lg:overflow-visible lg:p-2"
    >
      {tabs.map((tab, index) => {
        const selected = tab.id === value;
        const ids = adminTabIds(prefix, tab.id);
        return (
          <button
            key={tab.id}
            ref={(el) => {
              refs.current[index] = el;
            }}
            type="button"
            role="tab"
            id={ids.tab}
            aria-selected={selected}
            aria-controls={ids.panel}
            tabIndex={selected ? 0 : -1}
            title={tab.unavailable ? 'Not available in this build' : undefined}
            onClick={() => onChange(tab.id)}
            onKeyDown={(event) => onKeyDown(event, index)}
            className={cn(
              'inline-flex shrink-0 items-center gap-2.5 whitespace-nowrap rounded-[var(--r-md)] px-3 py-2 text-left text-sm transition-colors lg:w-full',
              'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent',
              selected
                ? 'bg-[var(--accent-weak)] font-semibold text-[var(--accent-strong)]'
                : 'font-medium text-foreground-muted hover:bg-surface-muted hover:text-foreground',
            )}
          >
            <Icon
              name={tab.icon}
              aria-hidden="true"
              className={cn('shrink-0', selected ? 'text-accent' : 'text-foreground-muted')}
            />
            <span className="truncate">{tab.label}</span>
            {tab.unavailable ? (
              <span className="ml-auto shrink-0 rounded-full border border-dashed border-border px-1.5 py-0.5 text-[10px] font-medium text-foreground-muted">
                Unavailable
              </span>
            ) : null}
          </button>
        );
      })}
    </div>
  );
}
