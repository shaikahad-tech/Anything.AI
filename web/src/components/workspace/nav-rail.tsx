import { useRef, type KeyboardEvent } from 'react';
import { Link } from 'react-router-dom';
import { WORKSPACE_TABS, TAB_LABEL, useUiStore, type WorkspaceTab } from '@/store/ui-store';
import {
  ArrowLeftIcon,
  ContradictionIcon,
  GraphIcon,
  SparkIcon,
  TimelineIcon,
} from '@/components/icons';
import { cn } from '@/lib/cn';
import { formatNumber } from '@/lib/format';

/** Stable ids so the tab and its panel can point at each other. */
export const tabId = (tab: WorkspaceTab): string => `ws-tab-${tab}`;
export const panelId = (tab: WorkspaceTab): string => `ws-panel-${tab}`;

const ICONS = {
  graph: GraphIcon,
  timeline: TimelineIcon,
  contradictions: ContradictionIcon,
} as const;

/**
 * The workspace's vertical tablist.
 *
 * Implemented as the ARIA tabs pattern rather than a row of buttons: one
 * `tablist`, one `tab` per panel, `aria-selected` on the current one, and a
 * roving tabindex so Tab moves *out* of the rail in one press instead of
 * stepping through every tab. Arrow keys, Home and End move within it.
 */
export function NavRail({
  counts,
}: {
  counts: Partial<Record<WorkspaceTab, number>>;
}) {
  const tab = useUiStore((store) => store.tab);
  const setTab = useUiStore((store) => store.setTab);
  const narrativeOpen = useUiStore((store) => store.narrativeOpen);
  const setNarrativeOpen = useUiStore((store) => store.setNarrativeOpen);
  const refs = useRef<Record<string, HTMLButtonElement | null>>({});

  const focusTab = (next: WorkspaceTab) => {
    setTab(next);
    setNarrativeOpen(false);
    refs.current[next]?.focus();
  };

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const index = WORKSPACE_TABS.indexOf(tab);
    switch (event.key) {
      case 'ArrowDown':
        event.preventDefault();
        focusTab(WORKSPACE_TABS[(index + 1) % WORKSPACE_TABS.length] ?? 'graph');
        break;
      case 'ArrowUp':
        event.preventDefault();
        focusTab(
          WORKSPACE_TABS[(index - 1 + WORKSPACE_TABS.length) % WORKSPACE_TABS.length] ?? 'graph',
        );
        break;
      case 'Home':
        event.preventDefault();
        focusTab(WORKSPACE_TABS[0] ?? 'graph');
        break;
      case 'End':
        event.preventDefault();
        focusTab(WORKSPACE_TABS[WORKSPACE_TABS.length - 1] ?? 'graph');
        break;
      default:
        break;
    }
  };

  return (
    <nav
      aria-label="Workspace"
      className="flex w-rail-collapsed shrink-0 flex-col items-center border-r border-line bg-surface py-2"
    >
      <Link
        to="/"
        aria-label="Back to all rabbit holes"
        title="All rabbit holes"
        className="grid size-8 place-items-center rounded-control border border-line bg-raised text-muted transition-colors duration-[180ms] ease-out hover:border-line-bright hover:text-ink"
      >
        <ArrowLeftIcon size={14} />
      </Link>

      <div
        role="tablist"
        aria-label="Views"
        aria-orientation="vertical"
        onKeyDown={onKeyDown}
        className="mt-4 flex flex-col items-center gap-1"
      >
        {WORKSPACE_TABS.map((item) => {
          const Icon = ICONS[item];
          const selected = tab === item && !narrativeOpen;
          const count = counts[item] ?? 0;
          return (
            <button
              key={item}
              ref={(element) => {
                refs.current[item] = element;
              }}
              id={tabId(item)}
              type="button"
              role="tab"
              aria-selected={selected}
              aria-controls={panelId(item)}
              tabIndex={selected ? 0 : -1}
              onClick={() => {
                setTab(item);
                setNarrativeOpen(false);
              }}
              className={cn(
                'relative flex w-[44px] flex-col items-center gap-1 rounded-control py-2',
                'transition-[background-color,color,border-color] duration-[180ms] ease-out',
                selected
                  ? 'border border-accent/40 bg-accent/10 text-accent-quiet'
                  : 'border border-transparent text-muted hover:bg-lift hover:text-ink',
              )}
            >
              <Icon size={15} />
              <span className="text-[10px] leading-none">{TAB_LABEL[item]}</span>
              {count > 0 ? (
                <span
                  className={cn(
                    'tnum absolute right-1 top-1 rounded-full px-1 font-mono text-[9px] leading-[11px]',
                    item === 'contradictions'
                      ? 'bg-danger/20 text-danger'
                      : 'bg-line-strong text-line-bright',
                  )}
                  aria-label={`${formatNumber(count)} items`}
                >
                  {count > 99 ? '99+' : count}
                </span>
              ) : null}
            </button>
          );
        })}
      </div>

      <div className="mt-auto flex flex-col items-center gap-1">
        <button
          type="button"
          onClick={() => setNarrativeOpen(!narrativeOpen)}
          aria-pressed={narrativeOpen}
          title="Write-up"
          className={cn(
            'flex w-[44px] flex-col items-center gap-1 rounded-control border py-2',
            'transition-[background-color,color,border-color] duration-[180ms] ease-out',
            narrativeOpen
              ? 'border-accent/40 bg-accent/10 text-accent-quiet'
              : 'border-transparent text-muted hover:bg-lift hover:text-ink',
          )}
        >
          <SparkIcon size={15} />
          <span className="text-[10px] leading-none">Write-up</span>
        </button>
      </div>
    </nav>
  );
}
