import { memo } from 'react';
import { Handle, Position, type Node, type NodeProps } from '@xyflow/react';
import type { NodeLabel } from '@/api/types';
import { cn } from '@/lib/cn';
import { NODE_COLORS, NODE_GLYPHS, type LodBand } from '@/lib/graph-theme';
import { formatPercent } from '@/lib/format';

export type RhmNodeData = {
  label: string;
  nodeType: NodeLabel;
  confidence: number | null;
  credibility: number | null;
  dimmed: boolean;
  focused: boolean;
  lod: LodBand;
  enterDelay: number;
  pulse: boolean;
  [key: string]: unknown;
};

export type RhmFlowNode = Node<RhmNodeData, 'rhm'>;

const TYPE_LABEL: Record<NodeLabel, string> = {
  Topic: 'Topic',
  Claim: 'Claim',
  Source: 'Source',
  Person: 'Person',
  Organization: 'Organization',
  Event: 'Event',
};

/**
 * One node body for every type. Type is carried by a 3px left border in the type
 * colour, never a filled background — a dense graph of filled nodes is unreadable.
 */
export const NodeView = memo(function NodeView({ data, selected }: NodeProps<RhmFlowNode>) {
  const color = NODE_COLORS[data.nodeType];
  const showLabel = data.lod !== 'far';
  const twoLines = data.lod === 'near';

  return (
    <div
      className={cn(
        'rhm-node-enter group relative flex h-full flex-col overflow-hidden rounded-node border bg-raised px-3 py-2 text-left',
        'transition-[opacity,box-shadow,transform,border-color] duration-[180ms] ease-out',
        data.pulse && 'rhm-node-pulse',
      )}
      style={{
        borderLeftWidth: 3,
        borderLeftColor: color,
        borderTopColor: selected ? 'var(--color-accent)' : `${color}66`,
        borderRightColor: selected ? 'var(--color-accent)' : `${color}66`,
        borderBottomColor: selected ? 'var(--color-accent)' : `${color}66`,
        maxWidth: 200,
        minWidth: 96,
        opacity: data.dimmed ? 0.25 : 1,
        transform: selected ? 'scale(1.02)' : 'scale(1)',
        boxShadow: selected ? '0 0 0 3px var(--accent-ring)' : undefined,
        ['--enter-delay' as string]: `${data.enterDelay}ms`,
      }}
    >
      <Handle type="target" position={Position.Left} isConnectable={false} />
      <div className="flex items-center gap-1.5">
        <span
          aria-hidden="true"
          className="grid size-3.5 shrink-0 place-items-center rounded-[3px] font-mono text-[8px] font-semibold leading-none"
          style={{ color, backgroundColor: `${color}1f` }}
        >
          {NODE_GLYPHS[data.nodeType]}
        </span>
        <span className="truncate text-micro uppercase tracking-[0.02em] text-muted">
          {TYPE_LABEL[data.nodeType]}
        </span>
        {data.confidence !== null && data.confidence !== undefined ? (
          <span className="tnum ml-auto font-mono text-micro text-line-bright">
            {formatPercent(data.confidence)}
          </span>
        ) : null}
      </div>

      {showLabel ? (
        <p
          className={cn(
            'mt-1 text-dense leading-[18px] text-ink',
            twoLines ? 'line-clamp-2' : 'line-clamp-1',
          )}
        >
          {data.label}
        </p>
      ) : null}

      <Handle type="source" position={Position.Right} isConnectable={false} />
    </div>
  );
});
