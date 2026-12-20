import { apiBase, authToken } from './client';
import type { NodeLabel, WsEdgeAdded, WsJobProgress, WsNodeAdded } from './types';

export type SocketEvent =
  | { kind: 'node_added'; node: WsNodeAdded }
  | { kind: 'edge_added'; edge: WsEdgeAdded }
  | { kind: 'job_progress'; progress: WsJobProgress }
  | { kind: 'unknown'; type: string };

const NODE_LABELS = new Set<NodeLabel>([
  'Topic',
  'Source',
  'Claim',
  'Person',
  'Organization',
  'Event',
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

function str(value: unknown): string | null {
  return typeof value === 'string' && value.length > 0 ? value : null;
}

function num(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : 0;
}

/**
 * Absolute WebSocket URL for a rabbit hole. The bearer token travels as a query
 * parameter because browsers cannot set headers on a WebSocket handshake; when
 * no token is stored the parameter is omitted and the backend uses its dev user.
 */
export function socketUrl(rabbitHoleId: string): string {
  const url = new URL(apiBase());
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
  url.pathname = `/ws/rabbitholes/${encodeURIComponent(rabbitHoleId)}`;
  url.search = '';
  const token = authToken();
  if (token) url.searchParams.set('token', token);
  return url.toString();
}

/** Decode one frame into a discriminated event, or null when it is not for us. */
export function parseSocketFrame(raw: string): SocketEvent | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw) as unknown;
  } catch {
    return null;
  }
  if (!isRecord(parsed)) return null;

  const type = str(parsed['type']);
  if (!type) return null;
  const payload = isRecord(parsed['payload']) ? parsed['payload'] : {};

  switch (type) {
    case 'node_added': {
      const id = str(payload['id']);
      if (!id) return null;
      const rawType = str(payload['type']) ?? str(payload['node_type']) ?? 'Claim';
      const nodeType: NodeLabel = NODE_LABELS.has(rawType as NodeLabel)
        ? (rawType as NodeLabel)
        : 'Claim';
      return {
        kind: 'node_added',
        node: { id, type: rawType, label: str(payload['label']) ?? id, node_type: nodeType },
      };
    }
    case 'edge_added': {
      const source = str(payload['source']);
      const target = str(payload['target']);
      if (!source || !target) return null;
      return {
        kind: 'edge_added',
        edge: {
          source,
          target,
          type: str(payload['type']) ?? 'default',
          confidence: num(payload['confidence']),
          rationale: str(payload['rationale']) ?? '',
        },
      };
    }
    case 'job_progress': {
      const stage = str(payload['stage']);
      if (!stage) return null;
      return {
        kind: 'job_progress',
        progress: { stage, status: str(payload['status']) ?? 'running' },
      };
    }
    default:
      return { kind: 'unknown', type };
  }
}
