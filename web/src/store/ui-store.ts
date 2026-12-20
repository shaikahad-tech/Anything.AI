import { create } from 'zustand';

export const WORKSPACE_TABS = ['graph', 'timeline', 'contradictions'] as const;
export type WorkspaceTab = (typeof WORKSPACE_TABS)[number];

export const TAB_LABEL: Record<WorkspaceTab, string> = {
  graph: 'Graph',
  timeline: 'Timeline',
  contradictions: 'Conflicts',
};

export const INSPECTOR_MIN = 280;
export const INSPECTOR_MAX = 560;
export const INSPECTOR_DEFAULT = 360;

export interface UiStore {
  /** Which panel the workspace is showing. */
  tab: WorkspaceTab;
  setTab: (tab: WorkspaceTab) => void;

  /** Inspector width in px, driven by the splitter. */
  inspectorWidth: number;
  setInspectorWidth: (width: number) => void;

  /** The narrative drawer sits over the inspector; it is not a tab. */
  narrativeOpen: boolean;
  setNarrativeOpen: (open: boolean) => void;

  /** Chat rail collapsed state, remembered for the session. */
  chatOpen: boolean;
  toggleChat: () => void;

  reset: () => void;
}

function clampWidth(width: number): number {
  if (!Number.isFinite(width)) return INSPECTOR_DEFAULT;
  return Math.min(INSPECTOR_MAX, Math.max(INSPECTOR_MIN, Math.round(width)));
}

export const useUiStore = create<UiStore>()((set, get) => ({
  tab: 'graph',
  setTab(tab) {
    set({ tab });
  },

  inspectorWidth: INSPECTOR_DEFAULT,
  setInspectorWidth(width) {
    set({ inspectorWidth: clampWidth(width) });
  },

  narrativeOpen: false,
  setNarrativeOpen(open) {
    set({ narrativeOpen: open });
  },

  chatOpen: true,
  toggleChat() {
    set({ chatOpen: !get().chatOpen });
  },

  reset() {
    set({
      tab: 'graph',
      inspectorWidth: INSPECTOR_DEFAULT,
      narrativeOpen: false,
      chatOpen: true,
    });
  },
}));
