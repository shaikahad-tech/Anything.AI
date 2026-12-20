import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '@/api/client';
import type { RabbitHoleResponse } from '@/api/types';
import { useGraphStore } from '@/store/graph-store';
import { useInsightsStore } from '@/store/insights-store';
import { useChatStore } from '@/store/chat-store';

export type WorkspaceState = 'loading' | 'ready' | 'missing' | 'error';

export interface UseWorkspaceDataResult {
  state: WorkspaceState;
  hole: RabbitHoleResponse | null;
  error: string | null;
  reload: () => void;
}

/**
 * Loads everything a workspace route needs, in one wave.
 *
 * Order is deliberate: the rabbit hole first (so a 404 shows the not-found
 * screen instead of an empty canvas), then the graph, then the slower insight
 * passes. The graph is not gated behind the insights — a researcher should be
 * able to read nodes while the contradiction pass is still running.
 */
export function useWorkspaceData(holeId: string | null | undefined): UseWorkspaceDataResult {
  const [state, setState] = useState<WorkspaceState>('loading');
  const [hole, setHole] = useState<RabbitHoleResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [nonce, setNonce] = useState(0);
  const controller = useRef<AbortController | null>(null);

  const reload = useCallback(() => {
    setNonce((value) => value + 1);
  }, []);

  const loadGraph = useGraphStore((store) => store.load);
  const loadInsights = useInsightsStore((store) => store.load);
  const resetChat = useChatStore((store) => store.clear);

  useEffect(() => {
    if (!holeId) {
      setState('missing');
      return;
    }

    let cancelled = false;
    controller.current?.abort();
    const next = new AbortController();
    controller.current = next;

    setState('loading');
    setError(null);

    const run = async () => {
      try {
        const record = await api.getHole(holeId, next.signal);
        if (cancelled) return;
        setHole(record);
        setState('ready');
      } catch (caught) {
        if (cancelled || (caught instanceof DOMException && caught.name === 'AbortError')) return;
        const message = caught instanceof Error ? caught.message : 'The rabbit hole could not be loaded.';
        const status = typeof caught === 'object' && caught !== null && 'status' in caught
          ? Number((caught as { status: unknown }).status)
          : 0;
        if (status === 404) {
          setState('missing');
          return;
        }
        setError(message);
        setState('error');
        return;
      }

      // Fire the heavier loads without awaiting: each store owns its own state
      // machine and its own error surface.
      void loadGraph(holeId);
      void loadInsights(holeId);
    };

    void run();

    return () => {
      cancelled = true;
      next.abort();
    };
  }, [holeId, nonce, loadGraph, loadInsights]);

  // A new rabbit hole is a new conversation.
  useEffect(() => {
    resetChat();
  }, [holeId, resetChat]);

  return { state, hole, error, reload };
}
