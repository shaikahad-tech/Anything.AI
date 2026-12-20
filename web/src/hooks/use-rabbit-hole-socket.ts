import { useEffect, useRef, useState } from 'react';
import { parseSocketFrame, socketUrl, type SocketEvent } from '@/api/ws';

export type SocketStatus = 'idle' | 'connecting' | 'open' | 'reconnecting' | 'closed';

export interface UseRabbitHoleSocketResult {
  status: SocketStatus;
  /** Epoch ms of the last frame that parsed into a known event. */
  lastEventAt: number | null;
}

const BASE_DELAY_MS = 500;
const MAX_DELAY_MS = 15_000;

/** Exponential backoff with jitter, capped at 15s. */
function backoff(attempt: number): number {
  const exponential = Math.min(MAX_DELAY_MS, BASE_DELAY_MS * 2 ** attempt);
  // ±20% jitter so a fleet of tabs does not reconnect in lockstep after a deploy.
  return Math.round(exponential * (0.8 + Math.random() * 0.4));
}

/**
 * Live feed for one rabbit hole.
 *
 * A busy crawl emits dozens of frames a second, and rendering each one would
 * thrash the graph. Frames are therefore buffered and merged once per animation
 * frame, so the caller receives an array of events — at most one render per
 * painted frame, whatever the socket is doing.
 *
 * Reconnection is ours, not the browser's: exponential backoff from 500ms
 * doubling to a 15s cap with jitter, stopped on unmount, with every handler
 * detached before the socket is closed so a late frame cannot touch a dead
 * component.
 */
export function useRabbitHoleSocket(
  holeId: string | null | undefined,
  onEvents: (events: SocketEvent[]) => void,
): UseRabbitHoleSocketResult {
  const [status, setStatus] = useState<SocketStatus>('idle');
  const [lastEventAt, setLastEventAt] = useState<number | null>(null);

  // The handler is held in a ref so a new inline callback never tears down the
  // socket — only a change of hole does that.
  const handler = useRef(onEvents);
  handler.current = onEvents;

  useEffect(() => {
    if (!holeId) {
      setStatus('idle');
      return;
    }

    let socket: WebSocket | null = null;
    let attempt = 0;
    let retryTimer: number | null = null;
    let frame: number | null = null;
    let buffer: SocketEvent[] = [];
    let closed = false;

    const flush = () => {
      frame = null;
      if (buffer.length === 0) return;
      const events = buffer;
      buffer = [];
      setLastEventAt(Date.now());
      handler.current(events);
    };

    const schedule = () => {
      if (frame !== null) return;
      frame = window.requestAnimationFrame(flush);
    };

    const connect = () => {
      if (closed) return;
      setStatus(attempt === 0 ? 'connecting' : 'reconnecting');

      let next: WebSocket;
      try {
        next = new WebSocket(socketUrl(holeId));
      } catch {
        // A malformed base URL throws synchronously; retrying will not fix it.
        setStatus('closed');
        return;
      }
      socket = next;

      next.addEventListener('open', () => {
        attempt = 0;
        setStatus('open');
      });

      next.addEventListener('message', (event: MessageEvent<string>) => {
        if (typeof event.data !== 'string') return;
        const parsed = parseSocketFrame(event.data);
        if (!parsed) return;
        buffer.push(parsed);
        schedule();
      });

      next.addEventListener('error', () => {
        // `close` always follows an error, so the retry is scheduled there.
      });

      next.addEventListener('close', () => {
        if (closed) return;
        setStatus('reconnecting');
        const delay = backoff(attempt);
        attempt += 1;
        retryTimer = window.setTimeout(connect, delay);
      });
    };

    connect();

    return () => {
      closed = true;
      if (retryTimer !== null) window.clearTimeout(retryTimer);
      if (frame !== null) window.cancelAnimationFrame(frame);
      buffer = [];
      if (socket) {
        // Detach before closing: a `close` handler that fires during teardown
        // would schedule a reconnect against an unmounted component.
        socket.onopen = null;
        socket.onmessage = null;
        socket.onerror = null;
        socket.onclose = null;
        socket.close();
      }
      socket = null;
      setStatus('idle');
    };
  }, [holeId]);

  return { status, lastEventAt };
}
