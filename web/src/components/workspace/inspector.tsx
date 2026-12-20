import { useCallback, useMemo, useState } from 'react';
import { api } from '@/api/client';
import type { GraphNode, RabbitHoleResponse } from '@/api/types';
import { useGraphStore, nodeProperties, selectedNode } from '@/store/graph-store';
import { NODE_COLORS, NODE_GLYPHS, SOURCE_TYPE_LABEL, edgeStroke } from '@/lib/graph-theme';
import { formatNumber, formatPercent, formatScore, hostOf, truncate } from '@/lib/format';
import { Button, IconButton } from '@/components/ui/button';
import { ConfidenceBar, CredibilityMeter } from '@/components/ui/credibility';
import { EmptyState, SectionHeading } from '@/components/ui/states';
import { StatusPill, Tag } from '@/components/ui/pill';
import { CloseIcon, ExternalLinkIcon, PlusIcon, TargetIcon } from '@/components/icons';
import { cn } from '@/lib/cn';

function PropertyRows({ node }: { node: GraphNode }) {
  const rows = nodeProperties(node);
  if (rows.length === 0) return null;

  return (
    <dl className="flex flex-col gap-1">
      {rows.map(([key, value]) => (
        <div key={key} className="flex items-baseline gap-2">
          <dt className="w-[92px] shrink-0 truncate text-micro text-line-bright">{key}</dt>
          <dd className="min-w-0 flex-1 break-words text-dense text-ink">
            {/^https?:\/\//.test(value) ? (
              <a
                href={value}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex max-w-full items-center gap-1 text-accent-quiet hover:underline"
              >
                <span className="truncate">{hostOf(value)}</span>
                <ExternalLinkIcon size={10} className="shrink-0" />
              </a>
            ) : (
              truncate(value, 160)
            )}
          </dd>
        </div>
      ))}
    </dl>
  );
}

function Neighbours({ id }: { id: string }) {
  // Selected as the raw arrays and filtered in a memo: a selector that built a
  // new array on every call would hand React a new snapshot each render.
  const allEdges = useGraphStore((store) => store.edges);
  const nodes = useGraphStore((store) => store.nodes);
  const select = useGraphStore((store) => store.select);

  const edges = useMemo(
    () => allEdges.filter((edge) => edge.source === id || edge.target === id),
    [allEdges, id],
  );

  if (edges.length === 0) {
    return <p className="text-micro text-line-bright">Nothing connects to this node yet.</p>;
  }

  const byId = new Map(nodes.map((node) => [node.id, node]));

  return (
    <ul className="flex flex-col">
      {edges.slice(0, 12).map((edge) => {
        const otherId = edge.source === id ? edge.target : edge.source;
        const other = byId.get(otherId);
        const confidence =
          typeof edge.data['confidence'] === 'number' ? (edge.data['confidence'] as number) : null;
        return (
          <li key={edge.id}>
            <button
              type="button"
              onClick={() => select(otherId)}
              className="flex w-full items-center gap-2 rounded-[4px] px-1 py-1 text-left transition-colors duration-[180ms] ease-out hover:bg-lift"
            >
              <span
                aria-hidden="true"
                className="h-[2px] w-3 shrink-0 rounded-full"
                style={{ backgroundColor: edgeStroke(edge.type, true) }}
              />
              <span className="min-w-0 flex-1 truncate text-dense text-ink">
                {other ? other.data.label : otherId}
              </span>
              <span className="shrink-0 font-mono text-micro text-line-bright">
                {edge.type === 'default' ? 'rel' : edge.type}
                {confidence !== null ? ` ${formatScore(confidence)}` : ''}
              </span>
            </button>
          </li>
        );
      })}
      {edges.length > 12 ? (
        <li className="px-1 pt-1 text-micro text-line-bright">
          +{formatNumber(edges.length - 12)} more connections
        </li>
      ) : null}
    </ul>
  );
}

function NodeDetail({ node, holeId }: { node: GraphNode; holeId: string }) {
  const select = useGraphStore((store) => store.select);
  const load = useGraphStore((store) => store.load);
  const [expanding, setExpanding] = useState(false);
  const [expandError, setExpandError] = useState<string | null>(null);

  const color = NODE_COLORS[node.data.node_type] ?? NODE_COLORS.Claim;

  const expand = useCallback(async () => {
    setExpanding(true);
    setExpandError(null);
    try {
      await api.expand(holeId, node.id, 1);
      await load(holeId);
    } catch (caught) {
      setExpandError(caught instanceof Error ? caught.message : 'The expansion could not be started.');
    } finally {
      setExpanding(false);
    }
  }, [holeId, node.id, load]);

  return (
    <div className="flex flex-col gap-3">
      <div className="flex items-start justify-between gap-2">
        <div className="flex min-w-0 items-start gap-2">
          <span
            aria-hidden="true"
            className="mt-[2px] grid size-4 shrink-0 place-items-center rounded-[3px] font-mono text-[9px] font-semibold"
            style={{ color, backgroundColor: `${color}1f` }}
          >
            {NODE_GLYPHS[node.data.node_type]}
          </span>
          <div className="min-w-0">
            <p className="text-micro uppercase tracking-[0.02em] text-muted">
              {node.data.node_type}
            </p>
            <h2 className="mt-0.5 break-words text-body font-semibold leading-[22px] text-ink">
              {node.data.label}
            </h2>
          </div>
        </div>
        <IconButton label="Clear selection" onClick={() => select(null)}>
          <CloseIcon size={13} />
        </IconButton>
      </div>

      <div className="flex flex-col gap-2 rounded-card border border-line bg-base p-2.5">
        <ConfidenceBar
          value={node.data.confidence ?? null}
          label="Extraction confidence"
          hint="How sure the extractor is that this is a real claim, not a summary."
        />
        <div className="flex items-center justify-between gap-2 border-t border-line pt-2">
          <span className="text-meta text-muted">Source credibility</span>
          <CredibilityMeter score={node.data.credibility_score ?? null} />
        </div>
      </div>

      {nodeProperties(node).length > 0 ? (
        <section aria-label="Properties" className="flex flex-col gap-1.5">
          <SectionHeading as="h3">Properties</SectionHeading>
          <PropertyRows node={node} />
        </section>
      ) : null}

      <section aria-label="Connections" className="flex flex-col gap-1.5">
        <SectionHeading as="h3">Connections</SectionHeading>
        <Neighbours id={node.id} />
      </section>

      <div className="flex flex-col gap-1.5 border-t border-line pt-3">
        <Button variant="secondary" size="sm" onClick={() => void expand()} disabled={expanding}>
          <PlusIcon size={12} />
          {expanding ? 'Expanding…' : 'Expand one hop'}
        </Button>
        {expandError ? (
          <p role="alert" className="text-micro text-danger">
            {expandError}
          </p>
        ) : (
          <p className="text-micro text-line-bright">
            Queues a follow-up crawl from this node. New claims land on the canvas live.
          </p>
        )}
        <p className="break-all font-mono text-[10px] leading-[14px] text-line-bright">
          id {node.id}
        </p>
      </div>
    </div>
  );
}

function HoleSummary({ hole }: { hole: RabbitHoleResponse }) {
  const select = useGraphStore((store) => store.select);
  const nodes = useGraphStore((store) => store.nodes);
  const truncated = useGraphStore((store) => store.truncated);

  return (
    <div className="flex flex-col gap-3">
      <div>
        <p className="text-micro uppercase tracking-[0.02em] text-muted">Rabbit hole</p>
        <h2 className="mt-0.5 break-words text-body font-semibold leading-[22px] text-ink">
          {hole.topic}
        </h2>
      </div>

      <div className="flex items-center gap-2">
        <StatusPill status={hole.status} />
        <Tag>depth {hole.depth}</Tag>
      </div>

      <dl className="grid grid-cols-3 gap-1.5">
        {[
          ['Sources', hole.source_count],
          ['Nodes', nodes.length || hole.node_count],
          ['Edges', hole.edge_count],
        ].map(([label, value]) => (
          <div key={String(label)} className="rounded-control border border-line bg-base px-2 py-1.5">
            <dt className="text-[10px] uppercase tracking-[0.02em] text-line-bright">{label}</dt>
            <dd className="tnum font-mono text-dense text-ink">{formatNumber(Number(value))}</dd>
          </div>
        ))}
      </dl>

      <div className="flex flex-wrap gap-1">
        {hole.source_types.map((type) => (
          <Tag key={type}>{SOURCE_TYPE_LABEL[type] ?? type}</Tag>
        ))}
      </div>

      {truncated ? (
        <p className="rounded-control border border-warning/40 bg-warning/10 px-2 py-1 text-micro text-warning">
          The graph is truncated to the largest {formatNumber(nodes.length)} nodes. Expand a node to
          pull in what was cut.
        </p>
      ) : null}

      <div className="border-t border-line pt-3">
        <EmptyState icon={<TargetIcon size={15} />} title="Nothing selected">
          Pick a node on the canvas — or press Tab to walk the graph and Enter to open one — to read
          its claim, its source and what it connects to.
        </EmptyState>
      </div>

      {nodes.length > 0 ? (
        <div className="flex flex-col gap-1.5">
          <SectionHeading as="h3">Highest confidence</SectionHeading>
          <ul className="flex flex-col">
            {[...nodes]
              .sort((a, b) => (b.data.confidence ?? 0) - (a.data.confidence ?? 0))
              .slice(0, 5)
              .map((node) => (
                <li key={node.id}>
                  <button
                    type="button"
                    onClick={() => select(node.id)}
                    className="flex w-full items-center gap-2 rounded-[4px] px-1 py-1 text-left transition-colors duration-[180ms] ease-out hover:bg-lift"
                  >
                    <span
                      aria-hidden="true"
                      className="size-1.5 shrink-0 rounded-full"
                      style={{ backgroundColor: NODE_COLORS[node.data.node_type] }}
                    />
                    <span className="min-w-0 flex-1 truncate text-dense text-ink">
                      {node.data.label}
                    </span>
                    <span className="tnum shrink-0 font-mono text-micro text-line-bright">
                      {formatPercent(node.data.confidence ?? null)}
                    </span>
                  </button>
                </li>
              ))}
          </ul>
        </div>
      ) : null}
    </div>
  );
}

/**
 * The right-hand column: what the current selection *is*.
 *
 * With nothing selected it becomes the rabbit hole's own summary — counts, depth,
 * source mix and the five most confident nodes — so the column is never an empty
 * grey rectangle, and a researcher can enter the graph without clicking first.
 */
export function Inspector({
  hole,
  width,
  className,
}: {
  hole: RabbitHoleResponse | null;
  width: number;
  className?: string;
}) {
  const node = useGraphStore(selectedNode);

  return (
    <aside
      aria-label="Inspector"
      className={cn(
        'flex min-h-0 shrink-0 flex-col overflow-y-auto overscroll-contain border-l border-line bg-surface',
        className,
      )}
      style={{ width }}
    >
      <div className="p-3">
        {node ? (
          hole ? (
            <NodeDetail node={node} holeId={hole.id} />
          ) : (
            <NodeDetail node={node} holeId="" />
          )
        ) : hole ? (
          <HoleSummary hole={hole} />
        ) : (
          <EmptyState title="Nothing to inspect">Open a rabbit hole to see its graph.</EmptyState>
        )}
      </div>
    </aside>
  );
}
