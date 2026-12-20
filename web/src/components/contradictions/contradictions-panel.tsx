import { useMemo } from 'react';
import type { ContradictionPair, SourceResponse } from '@/api/types';
import { formatScore, hostOf, relativeTime, truncate } from '@/lib/format';
import { SOURCE_TYPE_LABEL } from '@/lib/graph-theme';
import { ConfidenceBar, CredibilityMeter } from '@/components/ui/credibility';
import { Tag } from '@/components/ui/pill';
import { EmptyState, ErrorState, SectionHeading, SkeletonRows } from '@/components/ui/states';
import { ContradictionIcon, ExternalLinkIcon } from '@/components/icons';
import { useInsightsStore } from '@/store/insights-store';

function SourceLink({ source }: { source: SourceResponse }) {
  return (
    <a
      href={source.url}
      target="_blank"
      rel="noopener noreferrer"
      className="group inline-flex max-w-full items-center gap-1 text-micro text-accent-quiet hover:underline"
      title={source.title ?? source.url}
    >
      <span className="truncate">{source.title ?? hostOf(source.url)}</span>
      <ExternalLinkIcon size={11} className="shrink-0 opacity-70" />
    </a>
  );
}

function ClaimSide({
  label,
  text,
  source,
}: {
  label: string;
  text: string;
  source: SourceResponse;
}) {
  return (
    <div className="flex min-w-0 flex-col gap-1.5 rounded-card border border-line bg-base p-2.5">
      <div className="flex items-center justify-between gap-2">
        <span className="font-mono text-micro uppercase tracking-[0.02em] text-muted">{label}</span>
        <Tag>{SOURCE_TYPE_LABEL[source.source_type] ?? source.source_type}</Tag>
      </div>
      <p className="text-dense text-ink">{text}</p>
      <div className="mt-auto flex flex-col gap-1 border-t border-line pt-1.5">
        <SourceLink source={source} />
        <div className="flex items-center justify-between gap-2">
          <CredibilityMeter score={source.credibility_score} showLabel={false} />
          <span className="tnum font-mono text-micro text-line-bright">
            {relativeTime(source.retrieved_at ?? source.published_at)}
          </span>
        </div>
      </div>
    </div>
  );
}

function PairCard({ pair }: { pair: ContradictionPair }) {
  return (
    <article className="rounded-card border border-line bg-surface p-3">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-1.5">
          <span className="text-danger">
            <ContradictionIcon size={14} />
          </span>
          <span className="font-mono text-micro text-line-bright">
            {truncate(pair.claim_a_id, 8)} vs {truncate(pair.claim_b_id, 8)}
          </span>
        </div>
        <span className="tnum font-mono text-micro text-muted">
          score {formatScore(pair.confidence)}
        </span>
      </div>

      <div className="mt-2 grid gap-2 md:grid-cols-2">
        <ClaimSide label="Claim A" text={pair.claim_a_text} source={pair.source_a} />
        <ClaimSide label="Claim B" text={pair.claim_b_text} source={pair.source_b} />
      </div>

      <div className="mt-3 flex flex-col gap-2">
        <ConfidenceBar value={pair.confidence} label="Detector confidence" />
        {pair.llm_rationale ? (
          <p className="max-w-[68ch] border-l-2 border-danger/40 pl-2.5 text-dense text-muted">
            {pair.llm_rationale}
          </p>
        ) : null}
      </div>
    </article>
  );
}

export function ContradictionsPanel() {
  const pairs = useInsightsStore((state) => state.pairs);
  const total = useInsightsStore((state) => state.contradictionsTotal);
  const state = useInsightsStore((state) => state.contradictionsState);
  const error = useInsightsStore((state) => state.contradictionsError);
  const holeId = useInsightsStore((state) => state.holeId);
  const reload = useInsightsStore((state) => state.load);

  const sorted = useMemo(
    () => [...pairs].sort((a, b) => b.confidence - a.confidence),
    [pairs],
  );

  if (state === 'loading' || state === 'idle') {
    return (
      <div className="mx-auto w-full max-w-[880px] p-4">
        <SkeletonRows rows={3} />
      </div>
    );
  }

  if (state === 'error') {
    return (
      <div className="mx-auto w-full max-w-[880px] p-4">
        <ErrorState
          title="Contradictions unavailable"
          message={error ?? 'Contradictions could not be loaded.'}
          onRetry={() => {
            if (holeId) void reload(holeId);
          }}
        />
      </div>
    );
  }

  if (sorted.length === 0) {
    return (
      <div className="mx-auto w-full max-w-[880px] p-4">
        <EmptyState icon={<ContradictionIcon size={20} />} title="No contradictions detected">
          Every extracted claim currently agrees with the others, or the contradiction pass has not
          run yet. Pairs are added here as soon as two sources disagree and the detector scores the
          conflict.
        </EmptyState>
      </div>
    );
  }

  return (
    <div className="mx-auto flex w-full max-w-[880px] flex-col gap-3 px-4 py-4">
      <div className="flex items-baseline justify-between gap-3">
        <SectionHeading count={total}>Conflicting claims</SectionHeading>
        <p className="text-micro text-muted">Highest confidence first</p>
      </div>
      {sorted.map((pair) => (
        <PairCard key={`${pair.claim_a_id}:${pair.claim_b_id}`} pair={pair} />
      ))}
    </div>
  );
}
