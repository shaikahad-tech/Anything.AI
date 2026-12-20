import type { ReactNode } from 'react';
import { cn } from '@/lib/cn';
import { AlertIcon } from '@/components/icons';
import { Button } from './button';

/**
 * The four things a panel can be when it has no data: loading, empty, broken,
 * or heading a list. Each is a real, readable state — never a spinner on a
 * blank rectangle.
 */

export function Skeleton({ className }: { className?: string }) {
  return (
    <span
      aria-hidden="true"
      className={cn('block animate-pulse rounded-[3px] bg-line/70', className)}
    />
  );
}

/** Placeholder rows for a list that is still loading. */
export function SkeletonRows({ rows = 4, className }: { rows?: number; className?: string }) {
  return (
    <div className={cn('flex flex-col gap-2', className)} role="status" aria-label="Loading">
      {Array.from({ length: rows }, (_, index) => (
        <div key={index} className="rounded-card border border-line bg-surface p-3">
          <Skeleton className="h-3 w-1/3" />
          <Skeleton className="mt-2 h-3 w-full" />
          <Skeleton className="mt-1.5 h-3 w-4/5" />
        </div>
      ))}
    </div>
  );
}

export function EmptyState({
  icon,
  title,
  children,
  action,
  className,
}: {
  icon?: ReactNode;
  title: string;
  children?: ReactNode;
  action?: ReactNode;
  className?: string;
}) {
  return (
    <div
      className={cn(
        'flex flex-col items-start gap-2 rounded-card border border-line bg-surface/60 p-4',
        className,
      )}
    >
      {icon ? (
        <span className="grid size-7 place-items-center rounded-control border border-line bg-raised text-muted">
          {icon}
        </span>
      ) : null}
      <h3 className="text-dense font-semibold text-ink">{title}</h3>
      {children ? <div className="max-w-prose text-dense text-muted">{children}</div> : null}
      {action ? <div className="pt-1">{action}</div> : null}
    </div>
  );
}

export function ErrorState({
  title,
  message,
  onRetry,
  className,
}: {
  title: string;
  message: string;
  onRetry?: () => void;
  className?: string;
}) {
  return (
    <div
      role="alert"
      className={cn('rounded-card border border-danger/40 bg-danger/5 p-4', className)}
    >
      <div className="flex items-center gap-2">
        <span className="text-danger">
          <AlertIcon size={14} />
        </span>
        <h3 className="text-dense font-semibold text-ink">{title}</h3>
      </div>
      <p className="mt-1.5 max-w-prose text-dense text-muted">{message}</p>
      {onRetry ? (
        <Button variant="secondary" size="sm" className="mt-3" onClick={onRetry}>
          Try again
        </Button>
      ) : null}
    </div>
  );
}

/** A section heading: uppercase meta label, with an optional count. */
export function SectionHeading({
  children,
  count,
  as: Tag = 'h2',
  className,
  id,
}: {
  children: ReactNode;
  count?: number;
  as?: 'h1' | 'h2' | 'h3';
  className?: string;
  id?: string;
}) {
  return (
    <Tag
      id={id}
      className={cn(
        'flex items-center gap-2 text-heading font-semibold uppercase tracking-[0.02em] text-muted',
        className,
      )}
    >
      {children}
      {typeof count === 'number' ? (
        <span className="tnum rounded-[3px] border border-line px-1 font-mono text-micro normal-case tracking-normal text-line-bright">
          {count}
        </span>
      ) : null}
    </Tag>
  );
}
