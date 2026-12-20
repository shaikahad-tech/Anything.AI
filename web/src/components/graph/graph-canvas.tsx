import { useCallback, useEffect, useMemo, useRef } from 'react';
import {
  Background,
  BackgroundVariant,
  Controls,
  MarkerType,
  MiniMap,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  useStore,
  type EdgeTypes,
  type NodeTypes,
} from '@xyflow/react';
import { NODE_COLORS, edgeStroke, edgeWidth, LOD_LABEL, lodBand } from '@/lib/graph-theme';
import { useGraphStore } from '@/store/graph-store';
import { useMediaQuery } from '@/hooks/use-media-query';
import { usePrefersReducedMotion } from '@/lib/motion';
import { Button } from '@/components/ui/button';
import { EmptyState, ErrorState, Skeleton } from '@/components/ui/states';
import { GraphIcon, TargetIcon, RefreshIcon } from '@/components/icons';
import { EdgeView, type RhmFlowEdge } from './edge-view';
import { NodeView, type RhmFlowNode } from './node-view';

const nodeTypes = { rhm: NodeView } as unknown as NodeTypes;
const edgeTypes = { rhm: EdgeView } as unknown as EdgeTypes;

const LEGEND = Object.entries(NODE_COLORS) as Array<[keyof typeof NODE_COLORS, string]>;

function GraphLegend() {
  return (
    <ul className="pointer-events-auto absolute bottom-3 left-3 z-10 hidden items-center gap-3 rounded-card border border-line bg-surface/90 px-2.5 py-1.5 backdrop-blur-[2px] md:flex">
      {LEGEND.map(([label, color]) => (
        <li key={label} className="flex items-center gap-1.5 text-micro text-muted">
          <span
            aria-hidden="true"
            className="size-1.5 rounded-full"
            style={{ backgroundColor: color }}
          />
          {label}
        </li>
      ))}
    </ul>
  );
}

function GraphCanvasInner() {
  const nodes = useGraphStore((state) => state.nodes);
  const edges = useGraphStore((state) => state.edges);
  const positions = useGraphStore((state) => state.positions);
  const rings = useGraphStore((state) => state.rings);
  const selectedId = useGraphStore((state) => state.selectedId);
  const select = useGraphStore((state) => state.select);
  const freshIds = useGraphStore((state) => state.freshIds);
  const clearPulse = useGraphStore((state) => state.clearPulse);
  const truncated = useGraphStore((state) => state.truncated);
  const loadState = useGraphStore((state) => state.state);
  const error = useGraphStore((state) => state.error);
  const jobProgress = useGraphStore((state) => state.jobProgress);
  const relayout = useGraphStore((state) => state.relayout);
  const load = useGraphStore((state) => state.load);

  // Only the band, not the zoom value: the canvas re-renders at most twice per zoom gesture.
  const band = useStore((state) => lodBand(state.transform[2]));
  const reduced = usePrefersReducedMotion();
  const showMinimap = useMediaQuery('(min-width: 768px)');
  const { fitView } = useReactFlow();
  const fitted = useRef(false);

  const adjacency = useMemo(() => {
    const map = new Map<string, Set<string>>();
    for (const edge of edges) {
      const from = map.get(edge.source) ?? new Set<string>();
      from.add(edge.target);
      map.set(edge.source, from);
      const to = map.get(edge.target) ?? new Set<string>();
      to.add(edge.source);
      map.set(edge.target, to);
    }
    return map;
  }, [edges]);

  const flowNodes = useMemo<RhmFlowNode[]>(() => {
    const neighbours = selectedId ? adjacency.get(selectedId) : undefined;
    return nodes.map((node) => {
      const isSelected = node.id === selectedId;
      const isNeighbour = neighbours?.has(node.id) ?? false;
      const ring = rings[node.id] ?? 0;
      return {
        id: node.id,
        type: 'rhm',
        position: positions[node.id] ?? { x: 0, y: 0 },
        selected: isSelected,
        draggable: true,
        // Explicit box so the minimap can draw every node; height follows the
        // number of label lines the current LOD band allows.
        width: 200,
        height: band === 'far' ? 34 : band === 'mid' ? 54 : 72,
        data: {
          label: node.data.label,
          nodeType: node.data.node_type,
          confidence: node.data.confidence ?? null,
          credibility: node.data.credibility_score ?? null,
          dimmed: selectedId !== null && !isSelected && !isNeighbour,
          focused: isSelected || isNeighbour,
          lod: band,
          // Entrance stagger by ring, so a large graph lands inside 700ms.
          enterDelay: Math.min(560, ring * 34),
          pulse: freshIds.includes(node.id),
        },
      };
    });
  }, [nodes, positions, rings, selectedId, adjacency, band, freshIds]);

  const flowEdges = useMemo<RhmFlowEdge[]>(
    () =>
      edges.map((edge, index) => {
        const adjacent = selectedId !== null && (edge.source === selectedId || edge.target === selectedId);
        const dimmed = selectedId !== null && !adjacent;
        const isContradiction = edge.type === 'contradiction';
        const rationale =
          typeof edge.data['rationale'] === 'string' ? edge.data['rationale'] : '';
        return {
          id: edge.id,
          source: edge.source,
          target: edge.target,
          type: 'rhm',
          selectable: false,
          focusable: false,
          style: {
            stroke: edgeStroke(edge.type, adjacent),
            strokeWidth: edgeWidth(edge.type, adjacent),
          },
          markerEnd: isContradiction
            ? { type: MarkerType.ArrowClosed, color: '#E5484D', width: 14, height: 14 }
            : undefined,
          data: {
            rationale,
            confidence: typeof edge.data['confidence'] === 'number' ? edge.data['confidence'] : 0,
            label: isContradiction ? (edge.label ?? 'contradicts') : null,
            showLabel: isContradiction && band !== 'mid',
            dimmed,
            drawDelay: Math.min(240, index * 10),
          },
        };
      }),
    [edges, selectedId, band],
  );

  const onNodeClick = useCallback(
    (_event: unknown, node: RhmFlowNode) => {
      select(node.id);
    },
    [select],
  );

  const onPaneClick = useCallback(() => select(null), [select]);

  /**
   * React Flow's own keyboard selection (Enter or Space on a focused node)
   * arrives here, so the inspector stays in step with the canvas whichever way
   * the node was chosen.
   */
  const onSelectionChange = useCallback(
    ({ nodes: selected }: { nodes: RhmFlowNode[] }) => {
      select(selected[0]?.id ?? null);
    },
    [select],
  );

  const handleFit = useCallback(() => {
    void fitView({ padding: 0.2, duration: reduced ? 0 : 320 });
  }, [fitView, reduced]);

  const handleRelayout = useCallback(() => {
    relayout();
    window.requestAnimationFrame(() => void fitView({ padding: 0.2, duration: reduced ? 0 : 320 }));
  }, [relayout, fitView, reduced]);

  useEffect(() => {
    if (loadState !== 'ready' || nodes.length === 0 || fitted.current) return;
    fitted.current = true;
    // Wait one frame for React Flow to measure the node bodies, then fit.
    const handle = window.setTimeout(() => {
      void fitView({ padding: 0.2, duration: 0 });
    }, 120);
    return () => window.clearTimeout(handle);
  }, [loadState, nodes.length, fitView]);

  // The arrival pulse plays once; clear the flag so it never replays on re-render.
  useEffect(() => {
    if (freshIds.length === 0) return;
    const timer = window.setTimeout(() => clearPulse(), 700);
    return () => window.clearTimeout(timer);
  }, [freshIds, clearPulse]);

  const isEmpty = loadState === 'ready' && nodes.length === 0;

  return (
    <div className="relative h-full w-full">
      <ReactFlow
        nodes={flowNodes}
        edges={flowEdges}
        nodeTypes={nodeTypes}
        edgeTypes={edgeTypes}
        onNodeClick={onNodeClick}
        onPaneClick={onPaneClick}
        onSelectionChange={onSelectionChange}
        colorMode="dark"
        proOptions={{ hideAttribution: true }}
        minZoom={0.25}
        maxZoom={1.6}
        fitView
        fitViewOptions={{ padding: 0.2 }}
        nodesConnectable={false}
        nodesFocusable
        edgesFocusable={false}
        elevateNodesOnSelect
        deleteKeyCode={null}
        multiSelectionKeyCode={null}
        selectionKeyCode={null}
        panOnScroll
        zoomOnDoubleClick={false}
        className="bg-canvas"
        aria-label="Knowledge graph canvas"
      >
        <Background variant={BackgroundVariant.Dots} gap={20} size={1} color="#22262b" />
        <Controls showInteractive={false} position="bottom-right" />
        {showMinimap ? (
          <MiniMap
            position="top-right"
            pannable
            zoomable
            maskColor="rgba(11,11,14,0.72)"
            nodeStrokeWidth={0}
            nodeColor={(node) => {
              const typed = node as RhmFlowNode;
              return NODE_COLORS[typed.data.nodeType];
            }}
            className="!m-3"
          />
        ) : null}
      </ReactFlow>

      {/* Canvas chrome — pointer-events only on the controls themselves. */}
      <div className="pointer-events-none absolute inset-x-0 top-0 z-10 flex items-start justify-between gap-3 p-3">
        <div className="pointer-events-auto flex items-center gap-2">
          <div className="flex items-center gap-1 rounded-card border border-line bg-surface/90 p-0.5 backdrop-blur-[2px]">
            <Button size="sm" variant="ghost" onClick={handleFit} aria-label="Fit graph to view">
              <TargetIcon size={14} />
              Fit
            </Button>
            <Button
              size="sm"
              variant="ghost"
              onClick={handleRelayout}
              aria-label="Re-run the force layout"
            >
              <RefreshIcon size={14} />
              Relayout
            </Button>
          </div>
          <span className="hidden rounded-control border border-line bg-surface/90 px-2 py-0.5 font-mono text-micro text-line-bright sm:inline-block">
            {LOD_LABEL[band]}
          </span>
        </div>
        <div className="pointer-events-auto flex flex-col items-end gap-1.5">
          {truncated ? (
            <p
              role="status"
              className="rounded-control border border-warning/40 bg-warning/10 px-2 py-1 text-micro text-warning"
            >
              Graph truncated to the largest {nodes.length} nodes.
            </p>
          ) : null}
        </div>
      </div>

      {jobProgress ? (
        <div
          role="status"
          aria-live="polite"
          className="pointer-events-none absolute inset-x-0 top-0 z-20 flex items-center gap-2 border-b border-accent/30 bg-accent/10 px-3 py-1 backdrop-blur-[2px]"
        >
          <span aria-hidden="true" className="rhm-breathe size-1.5 rounded-full bg-accent-quiet" />
          <span className="text-micro text-accent-quiet">
            {jobProgress.stage}
            <span className="text-muted"> · {jobProgress.status}</span>
          </span>
        </div>
      ) : null}

      <GraphLegend />

      {loadState === 'loading' ? (
        <div className="absolute inset-0 z-30 grid place-items-center bg-canvas/80">
          <div className="w-[280px]">
            <Skeleton className="h-3 w-24" />
            <Skeleton className="mt-3 h-24 w-full" />
            <Skeleton className="mt-2 h-3 w-40" />
          </div>
        </div>
      ) : null}

      {loadState === 'error' ? (
        <div className="absolute inset-0 z-30 grid place-items-center bg-canvas/85 p-6">
          <div className="w-full max-w-[420px]">
            <ErrorState
              title="Graph unavailable"
              message={error ?? 'The graph could not be loaded.'}
              onRetry={() => {
                const holeId = useGraphStore.getState().holeId;
                if (holeId) {
                  useGraphStore.setState({ state: 'idle' });
                  void load(holeId);
                }
              }}
            />
          </div>
        </div>
      ) : null}

      {isEmpty ? (
        <div className="absolute inset-0 z-30 grid place-items-center p-6">
          <div className="w-full max-w-[440px]">
            <EmptyState icon={<GraphIcon size={20} />} title="No nodes yet">
              This rabbit hole has not produced any sources or claims. If a crawl is running, the
              graph fills in live as each claim is verified.
            </EmptyState>
          </div>
        </div>
      ) : null}
    </div>
  );
}

export function GraphCanvas() {
  return (
    <ReactFlowProvider>
      <GraphCanvasInner />
    </ReactFlowProvider>
  );
}
