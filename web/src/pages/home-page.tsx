import { useEffect, useMemo, useState } from 'react';
import type { RabbitHoleResponse } from '@/api/types';
import { useDocumentTitle } from '@/hooks/use-document-title';
import { useHolesStore } from '@/store/holes-store';
import { formatNumber, truncate } from '@/lib/format';
import { CreateHoleForm } from '@/components/home/create-hole-form';
import { HealthBadge } from '@/components/home/health-badge';
import { HoleRow } from '@/components/home/hole-row';
import { ConfirmDialog } from '@/components/ui/dialog';
import { SelectField } from '@/components/ui/field';
import { SectionHeading, EmptyState, ErrorState, SkeletonRows } from '@/components/ui/states';
import { GraphIcon } from '@/components/icons';

type Sort = 'recent' | 'topic' | 'sources';

const SORTS = [
  { value: 'recent', label: 'Newest first' },
  { value: 'topic', label: 'Topic A–Z' },
  { value: 'sources', label: 'Most sources' },
];

/**
 * The front door: start a rabbit hole, or pick up one you already mapped.
 *
 * The list is a work queue, not a gallery — each row is a link, its numbers are
 * mono so they line up, and the only destructive control is at the far right
 * where it cannot be hit by accident.
 */
export default function HomePage() {
  useDocumentTitle('Rabbit holes');

  const holes = useHolesStore((store) => store.holes);
  const state = useHolesStore((store) => store.state);
  const error = useHolesStore((store) => store.error);
  const load = useHolesStore((store) => store.load);
  const remove = useHolesStore((store) => store.remove);
  const deletingId = useHolesStore((store) => store.deletingId);

  const [sort, setSort] = useState<Sort>('recent');
  const [pending, setPending] = useState<RabbitHoleResponse | null>(null);

  useEffect(() => {
    void load();
  }, [load]);

  const sorted = useMemo(() => {
    const copy = [...holes];
    if (sort === 'topic') copy.sort((a, b) => a.topic.localeCompare(b.topic));
    if (sort === 'sources') copy.sort((a, b) => b.source_count - a.source_count);
    return copy;
  }, [holes, sort]);

  const totals = useMemo(
    () =>
      holes.reduce(
        (sum, hole) => ({
          sources: sum.sources + hole.source_count,
          nodes: sum.nodes + hole.node_count,
        }),
        { sources: 0, nodes: 0 },
      ),
    [holes],
  );

  return (
    <main id="main" tabIndex={-1} className="min-h-dvh bg-base">
      <header className="border-b border-line bg-surface">
        <div className="mx-auto flex h-11 w-full max-w-[1040px] items-center justify-between gap-3 px-4">
          <div className="flex items-center gap-2">
            <span className="grid size-5 place-items-center rounded-[4px] border border-line-strong bg-raised text-accent-quiet">
              <GraphIcon size={12} />
            </span>
            <span className="text-dense font-semibold tracking-[-0.01em] text-ink">
              Rabbit Hole Mapper
            </span>
          </div>
          <HealthBadge />
        </div>
      </header>

      <div className="mx-auto w-full max-w-[1040px] px-4 pb-16">
        <section className="pt-8" aria-labelledby="home-title">
          <h1 id="home-title" className="text-title font-semibold text-ink">
            Map a topic as a graph of claims
          </h1>
          <p className="mt-1 max-w-prose text-body text-muted">
            Give the crawler a question. It reads articles, threads, transcripts and papers, pulls
            out what each one actually claims, and shows you where they disagree.
          </p>
        </section>

        <section className="mt-5" aria-label="Start a rabbit hole">
          <CreateHoleForm />
        </section>

        <section className="mt-8" aria-labelledby="holes-heading">
          <div className="flex flex-wrap items-end justify-between gap-3">
            <SectionHeading id="holes-heading" count={holes.length}>
              Your rabbit holes
            </SectionHeading>
            <div className="flex items-end gap-3">
              {holes.length > 0 ? (
                <p className="pb-1.5 text-micro text-muted">
                  <span className="tnum font-mono text-ink">{formatNumber(totals.sources)}</span>{' '}
                  sources ·{' '}
                  <span className="tnum font-mono text-ink">{formatNumber(totals.nodes)}</span>{' '}
                  nodes in total
                </p>
              ) : null}
              {holes.length > 1 ? (
                <div className="w-[150px]">
                  <SelectField
                    id="sort-holes"
                    label="Sort"
                    value={sort}
                    onChange={(value) => setSort(value as Sort)}
                    options={SORTS}
                  />
                </div>
              ) : null}
            </div>
          </div>

          <div className="mt-3 rounded-card border border-line bg-surface px-3">
            {state === 'loading' && holes.length === 0 ? (
              <div className="py-3">
                <SkeletonRows rows={3} />
              </div>
            ) : null}

            {state === 'error' ? (
              <div className="py-3">
                <ErrorState
                  title="Rabbit holes unavailable"
                  message={error ?? 'The list could not be loaded.'}
                  onRetry={() => void load()}
                />
              </div>
            ) : null}

            {state !== 'error' && state !== 'loading' && holes.length === 0 ? (
              <div className="py-3">
                <EmptyState icon={<GraphIcon size={16} />} title="Nothing mapped yet">
                  Start with the form above. A shallow crawl on a narrow question finishes in a
                  couple of minutes and is usually the better first map.
                </EmptyState>
              </div>
            ) : null}

            {sorted.length > 0 ? (
              <ul className="divide-y-0">
                {sorted.map((hole) => (
                  <HoleRow
                    key={hole.id}
                    hole={hole}
                    onDelete={setPending}
                    deleting={deletingId === hole.id}
                  />
                ))}
              </ul>
            ) : null}
          </div>
        </section>
      </div>

      <ConfirmDialog
        open={pending !== null}
        title="Delete this rabbit hole?"
        description={
          pending
            ? `“${truncate(pending.topic, 80)}” and its ${formatNumber(
                pending.source_count,
              )} sources will be removed. This cannot be undone.`
            : ''
        }
        confirmLabel="Delete rabbit hole"
        busy={pending !== null && deletingId === pending.id}
        onCancel={() => setPending(null)}
        onConfirm={() => {
          if (!pending) return;
          void remove(pending).then(() => setPending(null));
        }}
      />
    </main>
  );
}
