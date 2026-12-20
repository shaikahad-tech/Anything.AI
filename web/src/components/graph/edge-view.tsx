import { memo } from 'react';
import { EdgeLabelRenderer, getBezierPath, type Edge, type EdgeProps } from '@xyflow/react';
import { cn } from '@/lib/cn';

export type RhmEdgeData = {
  rationale: string;
  confidence: number;
  label: string | null;
  showLabel: boolean;
  dimmed: boolean;
  drawDelay: number;
  [key: string]: unknown;
};

export type RhmFlowEdge = Edge<RhmEdgeData, 'rhm'>;

/**
 * Edge renderer.
 *
 * The draw-on animation animates `stroke-dashoffset` only, with the path length
 * normalised to 1 through `pathLength`, so the dash array never changes. Edges
 * that are not adjacent to the selection fade to 0.25 while the focused ones
 * stay at full strength.
 */
export const EdgeView = memo(function EdgeView({
  id,
  sourceX,
  sourceY,
  targetX,
  targetY,
  sourcePosition,
  targetPosition,
  data,
  markerEnd,
  style,
  selected,
}: EdgeProps<RhmFlowEdge>) {
  const [path, labelX, labelY] = getBezierPath({
    sourceX,
    sourceY,
    sourcePosition,
    targetX,
    targetY,
    targetPosition,
    curvature: 0.28,
  });

  const dimmed = data?.dimmed ?? false;
  const rationale = data?.rationale ?? '';
  const label = data?.label ?? null;
  const showLabel = data?.showLabel ?? false;
  const drawDelay = data?.drawDelay ?? 0;
  const isContradiction = typeof style?.stroke === 'string' && style.stroke === '#E5484D';

  return (
    <>
      <path
        d={path}
        fill="none"
        stroke="transparent"
        strokeWidth={14}
        className="react-flow__edge-interaction"
      />
      <path
        d={path}
        id={id}
        fill="none"
        pathLength={1}
        markerEnd={markerEnd}
        className={cn(
          'react-flow__edge-path transition-[opacity,stroke,stroke-width] duration-[180ms] ease-out',
          !isContradiction && 'rhm-edge-draw',
          isContradiction && 'rhm-dash',
          selected && '!opacity-100',
        )}
        style={{
          ...style,
          opacity: dimmed ? 0.25 : 1,
          ['--draw-delay' as string]: `${drawDelay}ms`,
        }}
      >
        {rationale ? <title>{rationale}</title> : null}
      </path>
      {showLabel && label ? (
        <EdgeLabelRenderer>
          <div
            className="pointer-events-none absolute rounded-[3px] border border-danger/40 bg-canvas px-1 py-px font-mono text-[9px] leading-[12px] text-danger"
            style={{
              transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px)`,
              opacity: dimmed ? 0.3 : 1,
            }}
          >
            {label}
          </div>
        </EdgeLabelRenderer>
      ) : null}
    </>
  );
});
