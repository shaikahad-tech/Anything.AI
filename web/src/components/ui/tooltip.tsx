import { useId, type ReactNode } from 'react';
import { cn } from '@/lib/cn';

/**
 * A hover/focus tooltip that costs no JavaScript to show.
 *
 * Visibility is CSS only (`group-hover` + `group-focus-within`), so a tooltip
 * appears on keyboard focus as reliably as on hover, and a hundred of them on a
 * dense screen attach no listeners. The description is wired with
 * `aria-describedby` so the content is available to a screen reader whether or
 * not the bubble is visible.
 */
export function Tooltip({
  label,
  children,
  side = 'bottom',
  className,
}: {
  label: string;
  children: ReactNode;
  side?: 'top' | 'bottom';
  className?: string;
}) {
  const id = useId();
  if (label.trim().length === 0) return <>{children}</>;

  return (
    <span className={cn('group relative inline-flex', className)} aria-describedby={id}>
      {children}
      <span
        id={id}
        role="tooltip"
        className={cn(
          'pointer-events-none absolute left-1/2 z-50 hidden w-max max-w-[280px] -translate-x-1/2',
          'rounded-control border border-line-strong bg-raised px-2 py-1 text-micro leading-[15px] text-ink shadow-lg',
          'group-hover:block group-focus-within:block',
          side === 'bottom' ? 'top-[calc(100%+6px)]' : 'bottom-[calc(100%+6px)]',
        )}
      >
        {label}
      </span>
    </span>
  );
}
