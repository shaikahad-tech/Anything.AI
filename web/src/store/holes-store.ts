import { create } from 'zustand';
import { api } from '@/api/client';
import type { RabbitHoleCreate, RabbitHoleResponse } from '@/api/types';

export type ListState = 'idle' | 'loading' | 'ready' | 'error';

export interface HolesStore {
  holes: RabbitHoleResponse[];
  state: ListState;
  error: string | null;

  creating: boolean;
  createError: string | null;

  /** Id of the hole whose delete request is in flight. */
  deletingId: string | null;

  load: () => Promise<void>;
  create: (input: RabbitHoleCreate) => Promise<RabbitHoleResponse>;
  clearCreateError: () => void;
  remove: (hole: RabbitHoleResponse) => Promise<void>;
}

export const useHolesStore = create<HolesStore>()((set, get) => ({
  holes: [],
  state: 'idle',
  error: null,
  creating: false,
  createError: null,
  deletingId: null,

  async load() {
    set({ state: 'loading', error: null });
    try {
      const holes = await api.listHoles();
      // Newest first: the list is a work queue, and the thing you just started
      // belongs at the top.
      const sorted = [...holes].sort(
        (a, b) => Date.parse(b.created_at) - Date.parse(a.created_at),
      );
      set({ holes: sorted, state: 'ready' });
    } catch (caught) {
      set({
        state: 'error',
        error: caught instanceof Error ? caught.message : 'Rabbit holes could not be loaded.',
      });
    }
  },

  async create(input) {
    set({ creating: true, createError: null });
    try {
      const hole = await api.createHole(input);
      set({
        holes: [hole, ...get().holes.filter((item) => item.id !== hole.id)],
        creating: false,
        state: 'ready',
      });
      return hole;
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : 'The rabbit hole could not be started.';
      set({ creating: false, createError: message });
      throw caught;
    }
  },

  clearCreateError() {
    if (get().createError !== null) set({ createError: null });
  },

  async remove(hole) {
    set({ deletingId: hole.id });
    try {
      await api.deleteHole(hole.id);
      set({
        holes: get().holes.filter((item) => item.id !== hole.id),
        deletingId: null,
      });
    } catch (caught) {
      set({
        deletingId: null,
        error: caught instanceof Error ? caught.message : 'The rabbit hole could not be deleted.',
      });
    }
  },
}));
