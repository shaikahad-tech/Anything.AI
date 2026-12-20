import { useCallback, useRef, type KeyboardEvent, type PointerEvent } from 'react';
import { cn } from '@/lib/cn';

const STEP = 8;
const STEP_LARGE = 32;

/**
 * The inspector's drag handle.
 *
 * It is a real control, not a decorative div: `role="separator"` with
 * `aria-valuenow/min/max`, focusable, and driven entirely from the keyboard —
 * arrows move ±8px, Shift-arrows ±32px, Home/End jump to the limits. Dragging
 * writes the same value the keyboard does, so there is no second code path.
 *
 * It does not animate while dragging. A transition on a value that follows the
 * pointer reads as lag, and the design contract excludes the splitter from
 * motion for exactly that reason.
 */
export function Splitter({
  value,
  min,
  max,
  onChange,
  label,
  className,
}: {
  value: number;
  min: number;
  max: number;
  onChange: (value: number) => void;
  label: string;
  className?: string;
}) {
  const dragging = useRef(false);
  const origin = useRef({ x: 0, width: value });

  const clamp = useCallback(
    (next: number) => Math.min(max, Math.max(min, Math.round(next))),
    [min, max],
  );

  const onPointerDown = (event: PointerEvent<HTMLDivElement>) => {
    dragging.current = true;
    origin.current = { x: event.clientX, width: value };
    event.currentTarget.setPointerCapture(event.pointerId);
    event.preventDefault();
  };

  const onPointerMove = (event: PointerEvent<HTMLDivElement>) => {
    if (!dragging.current) return;
    // The inspector is on the right, so dragging left widens it.
    onChange(clamp(origin.current.width - (event.clientX - origin.current.x)));
  };

  const endDrag = (event: PointerEvent<HTMLDivElement>) => {
    if (!dragging.current) return;
    dragging.current = false;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
  };

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const step = event.shiftKey ? STEP_LARGE : STEP;
    switch (event.key) {
      case 'ArrowLeft':
        event.preventDefault();
        onChange(clamp(value + step));
        break;
      case 'ArrowRight':
        event.preventDefault();
        onChange(clamp(value - step));
        break;
      case 'Home':
        event.preventDefault();
        onChange(min);
        break;
      case 'End':
        event.preventDefault();
        onChange(max);
        break;
      default:
        break;
    }
  };

  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label={label}
      aria-valuenow={Math.round(value)}
      aria-valuemin={min}
      aria-valuemax={max}
      aria-valuetext={`${Math.round(value)} pixels`}
      tabIndex={0}
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={endDrag}
      onPointerCancel={endDrag}
      onKeyDown={onKeyDown}
      className={cn(
        'group relative w-[5px] shrink-0 cursor-col-resize touch-none select-none',
        'bg-transparent',
        className,
      )}
    >
      <span
        aria-hidden="true"
        className={cn(
          'absolute inset-y-0 left-1/2 w-px -translate-x-1/2 bg-line',
          'transition-colors duration-[180ms] ease-out',
          'group-hover:bg-line-bright group-focus-visible:bg-accent-quiet',
        )}
      />
    </div>
  );
}
