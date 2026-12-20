import type { ButtonHTMLAttributes, ReactNode } from 'react';
import { cn } from '@/lib/cn';

type Variant = 'primary' | 'secondary' | 'ghost' | 'danger';
type Size = 'sm' | 'md';

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: Variant;
  size?: Size;
  children?: ReactNode;
}

/**
 * Primary is the one indigo button on a screen. Secondary is the raised default,
 * ghost is for toolbar chrome, danger is for the confirming half of a
 * destructive pair — never on its own.
 */
const VARIANTS: Record<Variant, string> = {
  primary:
    'border border-accent bg-accent text-white hover:bg-[#4a6fe6] active:bg-[#3559cc] disabled:border-accent/40 disabled:bg-accent/40 disabled:text-white/60',
  secondary:
    'border border-line-strong bg-raised text-ink hover:border-line-bright hover:bg-lift active:bg-raised disabled:border-line disabled:text-muted',
  ghost:
    'border border-transparent text-muted hover:bg-lift hover:text-ink active:bg-raised disabled:text-line-bright',
  danger:
    'border border-danger/50 bg-danger/10 text-danger hover:border-danger hover:bg-danger/20 active:bg-danger/25 disabled:border-danger/20 disabled:text-danger/50',
};

const SIZES: Record<Size, string> = {
  sm: 'h-7 gap-1.5 px-2 text-micro',
  md: 'h-8 gap-2 px-3 text-dense',
};

export function Button({ variant = 'secondary', size = 'md', className, type, children, ...rest }: ButtonProps) {
  return (
    <button
      type={type ?? 'button'}
      className={cn(
        'inline-flex select-none items-center justify-center rounded-control font-medium',
        'transition-[background-color,border-color,color,opacity] duration-[180ms] ease-out',
        'disabled:cursor-not-allowed',
        SIZES[size],
        VARIANTS[variant],
        className,
      )}
      {...rest}
    >
      {children}
    </button>
  );
}

export interface IconButtonProps extends Omit<ButtonHTMLAttributes<HTMLButtonElement>, 'aria-label'> {
  /** Required: an icon-only control has no accessible name without it. */
  label: string;
  tone?: 'default' | 'danger';
  children?: ReactNode;
}

/** A square, icon-only button. `label` becomes both the name and the tooltip. */
export function IconButton({ label, tone = 'default', className, type, children, ...rest }: IconButtonProps) {
  return (
    <button
      type={type ?? 'button'}
      aria-label={label}
      title={label}
      className={cn(
        'inline-grid size-7 shrink-0 place-items-center rounded-control border border-transparent',
        'transition-[background-color,border-color,color] duration-[180ms] ease-out',
        tone === 'danger'
          ? 'text-muted hover:border-danger/40 hover:bg-danger/10 hover:text-danger'
          : 'text-muted hover:bg-lift hover:text-ink',
        'disabled:cursor-not-allowed disabled:text-line disabled:hover:bg-transparent disabled:hover:text-line',
        className,
      )}
      {...rest}
    >
      {children}
    </button>
  );
}
