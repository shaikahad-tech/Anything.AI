import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '@/api/client';
import type { HealthResponse } from '@/api/types';

export type HealthState = 'loading' | 'ready' | 'error';

export interface UseHealthResult {
  state: HealthState;
  health: HealthResponse | null;
  error: string | null;
  refresh: () => void;
}

/** Re-check cadence while the tab is visible. */
const POLL_MS = 30_000;

/**
 * API health, polled.
 *
 * The badge in the home header is the only consumer: it needs a dot, a version
 * and a way to force a re-check. Polling pauses while the tab is hidden so a
 * background tab does not keep a laptop awake, and every in-flight request is
 * aborted on unmount or on a manual refresh.
 */
export function useHealth(): UseHealthResult {
  const [state, setState] = useState<HealthState>('loading');
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [nonce, setNonce] = useState(0);
  const controller = useRef<AbortController | null>(null);

  const refresh = useCallback(() => {
    setNonce((value) => value + 1);
  }, []);

  useEffect(() => {
    let cancelled = false;

    const check = async () => {
      controller.current?.abort();
      const next = new AbortController();
      controller.current = next;
      try {
        const response = await api.health(next.signal);
        if (cancelled) return;
        setHealth(response);
        setError(null);
        setState('ready');
      } catch (caught) {
        if (cancelled || (caught instanceof DOMException && caught.name === 'AbortError')) return;
        setHealth(null);
        setError(caught instanceof Error ? caught.message : 'The API is unreachable.');
        setState('error');
      }
    };

    void check();

    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void check();
    }, POLL_MS);

    const onVisible = () => {
      if (document.visibilityState === 'visible') void check();
    };
    document.addEventListener('visibilitychange', onVisible);

    return () => {
      cancelled = true;
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
      controller.current?.abort();
    };
  }, [nonce]);

  return { state, health, error, refresh };
}
