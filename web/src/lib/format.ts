/**
 * Presentation formatting.
 *
 * Every number the UI shows passes through here, so rounding, units and the
 * "unknown" fallback are decided once. Nothing in this file throws: a null, an
 * empty string and a malformed date all have a defined, quiet rendering.
 */

const EN_DASH = '—';

/** Numbers below this are shown as a percentage; above it, a 0–1 score. */
const PERCENT = new Intl.NumberFormat('en-IN', { maximumFractionDigits: 0 });

const DECIMAL = new Intl.NumberFormat('en-IN', {
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
});

const INTEGER = new Intl.NumberFormat('en-IN', { maximumFractionDigits: 0 });

const COMPACT = new Intl.NumberFormat('en-IN', {
  notation: 'compact',
  maximumFractionDigits: 1,
});

function isFiniteNumber(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}

/** `0.824` → `82%`. Null and NaN render as an em dash, never as `0%`. */
export function formatPercent(value: number | null | undefined, digits = 0): string {
  if (!isFiniteNumber(value)) return EN_DASH;
  const clamped = Math.min(1, Math.max(0, value));
  return `${(clamped * 100).toFixed(digits)}%`;
}

/** `0.824` → `0.8` — a model score on the 0–1 scale, one decimal. */
export function formatScore(value: number | null | undefined): string {
  if (!isFiniteNumber(value)) return EN_DASH;
  return DECIMAL.format(Math.min(1, Math.max(0, value)));
}

/** Grouped integer, compact above 100 000 (`1.2L`, `4.5Cr` in en-IN). */
export function formatNumber(value: number | null | undefined): string {
  if (!isFiniteNumber(value)) return EN_DASH;
  const rounded = Math.round(value);
  if (Math.abs(rounded) >= 100_000) return COMPACT.format(rounded);
  return INTEGER.format(rounded);
}

/** A count with its noun, pluralised: `1 source`, `12 sources`. */
export function formatCount(value: number | null | undefined, singular: string, plural?: string): string {
  const count = isFiniteNumber(value) ? Math.round(value) : 0;
  const noun = count === 1 ? singular : (plural ?? `${singular}s`);
  return `${PERCENT.format(count)} ${noun}`;
}

const RELATIVE_UNITS: Array<[Intl.RelativeTimeFormatUnit, number]> = [
  ['second', 60],
  ['minute', 60],
  ['hour', 24],
  ['day', 7],
  ['week', 4.348],
  ['month', 12],
  ['year', Number.POSITIVE_INFINITY],
];

const RELATIVE = new Intl.RelativeTimeFormat('en-IN', { numeric: 'auto' });

/**
 * `2024-05-01T09:00:00Z` → `3 days ago`. Accepts a null/blank value and
 * returns `—`; a future timestamp still reads correctly ("in 2 hours").
 */
export function relativeTime(value: string | null | undefined, now: number = Date.now()): string {
  if (typeof value !== 'string' || value.trim().length === 0) return EN_DASH;
  const then = Date.parse(value);
  if (!Number.isFinite(then)) return EN_DASH;

  let delta = (then - now) / 1000;
  if (Math.abs(delta) < 45) return 'just now';

  for (const [unit, span] of RELATIVE_UNITS) {
    if (Math.abs(delta) < span) {
      return RELATIVE.format(Math.round(delta), unit);
    }
    delta /= span;
  }
  return RELATIVE.format(Math.round(delta), 'year');
}

/** `2024-05-01T09:00:00Z` → `1 May 2024`. */
export function formatDate(value: string | null | undefined): string {
  if (typeof value !== 'string' || value.trim().length === 0) return EN_DASH;
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) return EN_DASH;
  return new Intl.DateTimeFormat('en-IN', {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
  }).format(new Date(parsed));
}

/** `2024-05-01T09:00:00Z` → `May 2024`, for timeline grouping. */
export function formatMonth(value: string | null | undefined): string {
  if (typeof value !== 'string' || value.trim().length === 0) return 'Undated';
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) return 'Undated';
  return new Intl.DateTimeFormat('en-IN', { month: 'short', year: 'numeric' }).format(
    new Date(parsed),
  );
}

/**
 * Bare host for a URL, without `www.`. Falls back to the raw string when it
 * will not parse, so a malformed source URL still shows something identifiable.
 */
export function hostOf(url: string | null | undefined): string {
  if (typeof url !== 'string' || url.trim().length === 0) return EN_DASH;
  try {
    const host = new URL(url).hostname;
    return host.replace(/^www\./, '');
  } catch {
    return url.replace(/^https?:\/\//, '').split('/')[0] ?? url;
  }
}

/** Cut to `max` characters on a word boundary where one is close, else hard-cut. */
export function truncate(value: string | null | undefined, max = 48): string {
  if (typeof value !== 'string') return '';
  const text = value.trim();
  if (text.length <= max) return text;
  const slice = text.slice(0, max);
  const lastSpace = slice.lastIndexOf(' ');
  const cut = lastSpace > max * 0.6 ? slice.slice(0, lastSpace) : slice;
  return `${cut.trimEnd()}…`;
}
