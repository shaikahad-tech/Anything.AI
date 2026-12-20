import type { ReactNode } from 'react';
import type { JobStatus } from '@/api/types';
import { cn } from '@/lib/cn';

const STATUS_STYLE: Record<JobStatus, { label: string; className: string; dot: string }> = {
  pending: {
    label: 'Queued',
    className: 'border-line-strong bg-raised text-muted',
    dot: 'bg-line-bright',
  },
  running: {
    label: 'Crawling',
    className: 'border-accent/40 bg-accent/10 text-accent-quiet',
    dot: 'bg-accent-quiet',
  },
  completed: {
    label: 'Complete',
    className: 'border-success/35 bg-success/10 text-success',
    dot: 'bg-success',
  },
  failed: {
    label: 'Failed',
    className: 'border-danger/40 bg-danger/10 text-danger',
    dot: 'bg-danger',
  },
};

/** Job state as a dot and a word — never colour alone. */
export function StatusPill({ status, className }: { status: JobStatus; className?: string }) {
  const style = STATUS_STYLE[status] ?? STATUS_STYLE.pending;
  return (
    <span
      className={cn(
        'inline-flex h-[20px] shrink-0 items-center gap-1.5 rounded-full border px-2 text-micro',
        style.className,
        className,
      )}
    >
      <span
        aria-hidden="true"
        className={cn('size-1.5 rounded-full', style.dot, status === 'running' && 'rhm-breathe')}
      />
      {style.label}
    </span>
  );
}

/** A neutral, monospace-ish label for a type, domain or count. */
export function Tag({
  children,
  tone = 'neutral',
  className,
}: {
  children: ReactNode;
  tone?: 'neutral' | 'accent' | 'danger';
  className?: string;
}) {
  const tones = {
    neutral: 'border-line-strong bg-raised text-muted',
    accent: 'border-accent/40 bg-accent/10 text-accent-quiet',
    danger: 'border-danger/40 bg-danger/10 text-danger',
  } as const;

  return (
    <span
      className={cn(
        'inline-flex h-[18px] shrink-0 items-center rounded-[4px] border px-1.5 text-micro leading-none',
        tones[tone],
        className,
      )}
    >
      {children}
    </span>
  );
}
