import { create } from 'zustand';
import { api } from '@/api/client';
import type { GraphEdge, GraphNode, NodeLabel, WsJobProgress } from '@/api/types';
import type { SocketEvent } from '@/api/ws';
import { computeLayout, placeNearCentroid, type Point } from '@/lib/layout';

export type LoadState = 'idle' | 'loading' | 'ready' | 'error';

export interface GraphStore {
  holeId: string | null;
  nodes: GraphNode[];
  edges: GraphEdge[];
  /** Position per node id, produced by the deterministic layout. */
  positions: Record<string, Point>;
  /** BFS ring per node id — drives the staggered entrance. */
  rings: Record<string, number>;
  selectedId: string | null;
  /** Nodes that just landed over the socket and still owe an arrival pulse. */
  freshIds: string[];
  truncated: boolean;
  state: LoadState;
  error: string | null;
  jobProgress: WsJobProgress | null;

  load: (holeId: string) => Promise<void>;
  select: (id: string | null) => void;
  relayout: () => void;
  clearPulse: () => void;
  applyEvents: (events: SocketEvent[]) => void;
  reset: () => void;
}

const EMPTY = {
  nodes: [] as GraphNode[],
  edges: [] as GraphEdge[],
  positions: {} as Record<string, Point>,
  rings: {} as Record<string, number>,
  selectedId: null as string | null,
  freshIds: [] as string[],
  truncated: false,
  jobProgress: null as WsJobProgress | null,
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

/** Coerce whatever the socket called a node type into a real NodeLabel. */
function asNodeLabel(value: unknown): NodeLabel {
  switch (value) {
    case 'Topic':
    case 'Source':
    case 'Claim':
    case 'Person':
    case 'Organization':
    case 'Event':
      return value;
    default:
      return 'Claim';
  }
}

function asEdgeType(value: string): GraphEdge['type'] {
  switch (value) {
    case 'contradiction':
    case 'support':
    case 'temporal':
    case 'default':
      return value;
    default:
      return 'default';
  }
}

export const useGraphStore = create<GraphStore>()((set, get) => ({
  holeId: null,
  ...EMPTY,
  state: 'idle',
  error: null,

  async load(holeId) {
    // A different hole resets everything; the same hole keeps the picture on
    // screen while it refreshes, so a reconnect does not blank the canvas.
    if (get().holeId !== holeId) set({ ...EMPTY, holeId, state: 'loading', error: null });
    else set({ state: 'loading', error: null });

    try {
      const graph = await api.getGraph(holeId);
      const { positions, rings } = computeLayout(graph.nodes, graph.edges);
      set({
        nodes: graph.nodes,
        edges: graph.edges,
        positions,
        rings,
        truncated: graph.truncated,
        state: 'ready',
        error: null,
        freshIds: [],
      });
    } catch (caught) {
      if (caught instanceof DOMException && caught.name === 'AbortError') return;
      set({
        state: 'error',
        error: caught instanceof Error ? caught.message : 'The graph could not be loaded.',
      });
    }
  },

  select(id) {
    set({ selectedId: id });
  },

  relayout() {
    const { nodes, edges } = get();
    if (nodes.length === 0) return;
    const { positions, rings } = computeLayout(nodes, edges);
    set({ positions, rings });
  },

  clearPulse() {
    if (get().freshIds.length === 0) return;
    set({ freshIds: [] });
  },

  /**
   * Merge buffered socket frames in one go.
   *
   * New nodes are placed next to their neighbours and are *not* re-laid-out —
   * a single insertion must never shuffle a graph someone is reading. They keep
   * their id in `freshIds` until the pulse animation has played.
   */
  applyEvents(events) {
    if (events.length === 0) return;

    const nodes = [...get().nodes];
    const edges = [...get().edges];
    const positions = { ...get().positions };
    const rings = { ...get().rings };
    const known = new Set(nodes.map((node) => node.id));
    const fresh: string[] = [];
    let progress: WsJobProgress | null = get().jobProgress;

    for (const event of events) {
      if (event.kind === 'node_added') {
        const { node } = event;
        if (known.has(node.id)) continue;
        known.add(node.id);

        const neighbours = edges
          .filter((edge) => edge.source === node.id || edge.target === node.id)
          .map((edge) => (edge.source === node.id ? edge.target : edge.source));

        positions[node.id] = placeNearCentroid(positions, neighbours, node.id);
        rings[node.id] = 0;
        fresh.push(node.id);

        nodes.push({
          id: node.id,
          type: 'rhm',
          data: {
            label: node.label,
            node_type: node.node_type ?? asNodeLabel(node.type),
            properties: {},
          },
          position: positions[node.id],
        });
        continue;
      }

      if (event.kind === 'edge_added') {
        const { edge } = event;
        const id = `${edge.source}->${edge.target}:${edge.type}`;
        if (edges.some((existing) => existing.id === id)) continue;
        edges.push({
          id,
          source: edge.source,
          target: edge.target,
          type: asEdgeType(edge.type),
          data: { rationale: edge.rationale, confidence: edge.confidence },
          label: edge.type === 'contradiction' ? 'contradicts' : null,
          animated: false,
        });
        continue;
      }

      if (event.kind === 'job_progress') {
        progress = event.progress;
      }
    }

    set({
      nodes,
      edges,
      positions,
      rings,
      jobProgress: progress,
      freshIds: fresh.length > 0 ? [...get().freshIds, ...fresh] : get().freshIds,
    });
  },

  reset() {
    set({ ...EMPTY, holeId: null, state: 'idle', error: null });
  },
}));

/** The selected node, or null. Read through this rather than filtering in JSX. */
export function selectedNode(state: GraphStore): GraphNode | null {
  if (!state.selectedId) return null;
  return state.nodes.find((node) => node.id === state.selectedId) ?? null;
}

/** A property bag rendered as key/value rows, sorted for a stable reading order. */
export function nodeProperties(node: GraphNode | null): Array<[string, string]> {
  if (!node) return [];
  return Object.entries(node.data.properties ?? {})
    .filter(([, value]) => value !== null && value !== undefined && value !== '')
    .map(([key, value]): [string, string] => [
      key,
      isRecord(value) || Array.isArray(value) ? JSON.stringify(value) : String(value),
    ])
    .sort(([a], [b]) => a.localeCompare(b));
}
