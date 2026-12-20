import { useMemo, useState } from 'react';
import type { NarrativeType } from '@/api/types';
import { useInsightsStore } from '@/store/insights-store';
import { Button } from '@/components/ui/button';
import { EmptyState, ErrorState, SectionHeading, Skeleton } from '@/components/ui/states';
import { CheckIcon, DownloadIcon, SparkIcon } from '@/components/icons';
import { cn } from '@/lib/cn';

const MODES: Array<{ value: NarrativeType; label: string; hint: string }> = [
  {
    value: 'narrative',
    label: 'Narrative',
    hint: 'What the evidence supports, in order of strength.',
  },
  {
    value: 'devils_advocate',
    label: "Devil's advocate",
    hint: 'The strongest case against the prevailing reading.',
  },
];

/**
 * The write-up.
 *
 * Two modes, one column of prose. The text is generated on demand — it is a
 * model call, not a cached field — so the panel starts empty and explains what
 * the two buttons do rather than pretending to have content.
 */
export function NarrativePanel({ holeId }: { holeId: string }) {
  const narrative = useInsightsStore((store) => store.narrative);
  const type = useInsightsStore((store) => store.narrativeType);
  const state = useInsightsStore((store) => store.narrativeState);
  const error = useInsightsStore((store) => store.narrativeError);
  const loadNarrative = useInsightsStore((store) => store.loadNarrative);
  const [copied, setCopied] = useState(false);

  const paragraphs = useMemo(
    () =>
      (narrative ?? '')
        .split(/\n{2,}/)
        .map((paragraph) => paragraph.trim())
        .filter((paragraph) => paragraph.length > 0),
    [narrative],
  );

  const copy = async () => {
    if (!narrative) return;
    try {
      await navigator.clipboard.writeText(narrative);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    } catch {
      // Clipboard access can be denied; the text is on screen either way.
      setCopied(false);
    }
  };

  const busy = state === 'loading';

  return (
    <div className="flex min-h-0 flex-col gap-3 p-3">
      <div className="flex items-center justify-between gap-2">
        <SectionHeading as="h2">Write-up</SectionHeading>
        {narrative && !busy ? (
          <Button variant="ghost" size="sm" onClick={() => void copy()} aria-label="Copy the write-up">
            {copied ? <CheckIcon size={12} /> : <DownloadIcon size={12} />}
            {copied ? 'Copied' : 'Copy'}
          </Button>
        ) : null}
      </div>

      <div className="grid grid-cols-2 gap-1 rounded-control border border-line bg-base p-1">
        {MODES.map((mode) => (
          <button
            key={mode.value}
            type="button"
            aria-pressed={type === mode.value}
            disabled={busy}
            onClick={() => void loadNarrative(holeId, mode.value)}
            className={cn(
              'rounded-[4px] px-2 py-1.5 text-left transition-colors duration-[180ms] ease-out',
              type === mode.value ? 'bg-accent/15 text-ink' : 'text-muted hover:bg-lift hover:text-ink',
              busy && 'cursor-not-allowed opacity-60',
            )}
          >
            <span className="block text-dense">{mode.label}</span>
            <span className="mt-0.5 block text-micro text-muted">{mode.hint}</span>
          </button>
        ))}
      </div>

      {busy ? (
        <div className="flex flex-col gap-2 py-2" role="status" aria-live="polite">
          <span className="text-micro uppercase tracking-[0.02em] text-line-bright">
            Reading the graph…
          </span>
          <Skeleton className="h-3 w-full" />
          <Skeleton className="h-3 w-[92%]" />
          <Skeleton className="h-3 w-[70%]" />
        </div>
      ) : null}

      {state === 'error' ? (
        <ErrorState
          title="The write-up failed"
          message={error ?? 'The narrative could not be generated.'}
          onRetry={() => void loadNarrative(holeId, type)}
        />
      ) : null}

      {!busy && state !== 'error' && paragraphs.length === 0 ? (
        <EmptyState icon={<SparkIcon size={15} />} title="Nothing written yet">
          Pick a mode above. The write-up is built only from claims already in this graph, and it
          says so when the evidence is thin.
        </EmptyState>
      ) : null}

      {!busy && paragraphs.length > 0 ? (
        <article className="flex flex-col gap-2.5">
          {paragraphs.map((paragraph, index) => (
            <p key={index} className="max-w-prose text-body text-ink">
              {paragraph}
            </p>
          ))}
        </article>
      ) : null}
    </div>
  );
}
