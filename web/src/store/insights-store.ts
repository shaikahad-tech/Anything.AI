import { create } from 'zustand';
import { api } from '@/api/client';
import type { ContradictionPair, NarrativeType, TimelineEvent } from '@/api/types';

export type InsightState = 'idle' | 'loading' | 'ready' | 'error';

export interface InsightsStore {
  holeId: string | null;

  events: TimelineEvent[];
  timelineState: InsightState;
  timelineError: string | null;

  pairs: ContradictionPair[];
  contradictionsTotal: number;
  contradictionsState: InsightState;
  contradictionsError: string | null;

  narrative: string | null;
  narrativeType: NarrativeType;
  narrativeState: InsightState;
  narrativeError: string | null;

  load: (holeId: string) => Promise<void>;
  loadTimeline: (holeId: string) => Promise<void>;
  loadContradictions: (holeId: string) => Promise<void>;
  loadNarrative: (holeId: string, type: NarrativeType) => Promise<void>;
  reset: () => void;
}

const EMPTY = {
  events: [] as TimelineEvent[],
  timelineState: 'idle' as InsightState,
  timelineError: null as string | null,
  pairs: [] as ContradictionPair[],
  contradictionsTotal: 0,
  contradictionsState: 'idle' as InsightState,
  contradictionsError: null as string | null,
  narrative: null as string | null,
  narrativeType: 'narrative' as NarrativeType,
  narrativeState: 'idle' as InsightState,
  narrativeError: null as string | null,
};

function messageOf(caught: unknown, fallback: string): string {
  return caught instanceof Error && caught.message.length > 0 ? caught.message : fallback;
}

/**
 * Timeline, contradictions and narrative — the three reads that are derived
 * from the graph rather than being the graph.
 *
 * Each owns its own state machine: a failed contradiction pass must not take
 * the timeline down with it, and the timeline can render while the narrative is
 * still being written.
 */
export const useInsightsStore = create<InsightsStore>()((set, get) => ({
  holeId: null,
  ...EMPTY,

  async load(holeId) {
    if (get().holeId !== holeId) set({ ...EMPTY, holeId });
    // Independent passes, started together — the timeline is cheap and should
    // not wait behind the contradiction detector.
    await Promise.all([
      get().loadTimeline(holeId),
      get().loadContradictions(holeId),
    ]);
  },

  async loadTimeline(holeId) {
    set({ timelineState: 'loading', timelineError: null });
    try {
      const response = await api.getTimeline(holeId);
      const events = [...response.events].sort((a, b) => {
        const left = a.date_start ? Date.parse(a.date_start) : Number.POSITIVE_INFINITY;
        const right = b.date_start ? Date.parse(b.date_start) : Number.POSITIVE_INFINITY;
        if (!Number.isFinite(left) && !Number.isFinite(right)) return 0;
        if (!Number.isFinite(left)) return 1;
        if (!Number.isFinite(right)) return -1;
        return left - right;
      });
      set({ events, timelineState: 'ready' });
    } catch (caught) {
      set({
        timelineState: 'error',
        timelineError: messageOf(caught, 'The timeline could not be loaded.'),
      });
    }
  },

  async loadContradictions(holeId) {
    set({ contradictionsState: 'loading', contradictionsError: null });
    try {
      const response = await api.getContradictions(holeId);
      set({
        pairs: response.pairs,
        contradictionsTotal: response.total,
        contradictionsState: 'ready',
      });
    } catch (caught) {
      set({
        contradictionsState: 'error',
        contradictionsError: messageOf(caught, 'Contradictions could not be loaded.'),
      });
    }
  },

  async loadNarrative(holeId, type) {
    set({ narrativeState: 'loading', narrativeError: null, narrativeType: type });
    try {
      const response =
        type === 'devils_advocate'
          ? await api.devilsAdvocate(holeId)
          : await api.narrative(holeId);
      set({ narrative: response.text, narrativeState: 'ready' });
    } catch (caught) {
      set({
        narrativeState: 'error',
        narrativeError: messageOf(caught, 'The write-up could not be generated.'),
      });
    }
  },

  reset() {
    set({ ...EMPTY, holeId: null });
  },
}));
