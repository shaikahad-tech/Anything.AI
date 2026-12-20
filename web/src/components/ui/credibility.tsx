import { cn } from '@/lib/cn';
import { formatPercent, formatScore } from '@/lib/format';

/**
 * Two meters, one vocabulary.
 *
 * A credibility score answers "how much should I trust this source"; a
 * confidence value answers "how sure is the model". Both are 0–1, both are
 * shown as a number *and* a bar, and neither is shown as a bare colour — the
 * band word is in the accessible name.
 */

type Band = 'high' | 'medium' | 'low' | 'unknown';

function bandOf(score: number | null | undefined): Band {
  if (typeof score !== 'number' || !Number.isFinite(score)) return 'unknown';
  if (score >= 0.7) return 'high';
  if (score >= 0.4) return 'medium';
  return 'low';
}

const BAND: Record<Band, { label: string; fill: string; text: string }> = {
  high: { label: 'strong', fill: 'bg-success', text: 'text-success' },
  medium: { label: 'mixed', fill: 'bg-warning', text: 'text-warning' },
  low: { label: 'weak', fill: 'bg-danger', text: 'text-danger' },
  unknown: { label: 'unrated', fill: 'bg-line-strong', text: 'text-muted' },
};

/**
 * A five-segment credibility meter. Segments rather than a continuous bar: the
 * eye reads "3 of 5" faster than it reads a length, and it survives being 18px
 * wide inside a table row.
 */
export function CredibilityMeter({
  score,
  showLabel = true,
  className,
}: {
  score: number | null | undefined;
  showLabel?: boolean;
  className?: string;
}) {
  const band = bandOf(score);
  const value = typeof score === 'number' && Number.isFinite(score) ? Math.min(1, Math.max(0, score)) : 0;
  const filled = Math.round(value * 5);

  return (
    <span
      className={cn('inline-flex items-center gap-1.5', className)}
      role="img"
      aria-label={
        band === 'unknown'
          ? 'Credibility not scored'
          : `Credibility ${formatScore(score)}, ${BAND[band].label}`
      }
    >
      <span aria-hidden="true" className="flex items-center gap-[2px]">
        {[0, 1, 2, 3, 4].map((segment) => (
          <span
            key={segment}
            className={cn(
              'h-[10px] w-[3px] rounded-[1px]',
              segment < filled ? BAND[band].fill : 'bg-line',
            )}
          />
        ))}
      </span>
      {showLabel ? (
        <span aria-hidden="true" className={cn('tnum font-mono text-micro', BAND[band].text)}>
          {band === 'unknown' ? '—' : formatScore(score)}
        </span>
      ) : null}
    </span>
  );
}

/**
 * A labelled 0–1 bar for a model's own confidence. Rendered as a `meter` so the
 * value is available to assistive technology and is not colour-only.
 */
export function ConfidenceBar({
  value,
  label,
  hint,
  className,
}: {
  value: number | null | undefined;
  label: string;
  hint?: string;
  className?: string;
}) {
  const numeric = typeof value === 'number' && Number.isFinite(value) ? Math.min(1, Math.max(0, value)) : 0;
  const band = bandOf(value);

  return (
    <div className={cn('flex flex-col gap-1', className)}>
      <div className="flex items-baseline justify-between gap-3">
        <span className="text-meta text-muted">{label}</span>
        <span className="tnum font-mono text-micro text-ink">{formatPercent(numeric)}</span>
      </div>
      <div
        role="meter"
        aria-label={label}
        aria-valuemin={0}
        aria-valuemax={1}
        aria-valuenow={numeric}
        aria-valuetext={formatPercent(numeric)}
        className="h-[3px] w-full overflow-hidden rounded-full bg-line"
      >
        <div
          className={cn('h-full rounded-full transition-[width] duration-300 ease-out', BAND[band].fill)}
          style={{ width: `${Math.round(numeric * 100)}%` }}
        />
      </div>
      {hint ? <p className="text-micro text-line-bright">{hint}</p> : null}
    </div>
  );
}
