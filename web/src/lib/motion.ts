import { useEffect, useState } from 'react';
import { useReducedMotion } from 'motion/react';
import type { Transition } from 'motion/react';

/**
 * Motion presets.
 *
 * Four springs, named after what they do rather than how they feel:
 *
 * - `snap`   — a control acknowledging a press (toolbar toggles, chips).
 * - `settle` — a panel or card arriving; the default for anything large.
 * - `weight` — something heavy moving a short distance (the inspector split).
 * - `tight`  — a small, fast, high-stiffness move (tab underline, dot).
 *
 * Durations are not used: springs are interruptible, and every one of these is
 * skipped when the user prefers reduced motion.
 */

export const spring = {
  snap: { type: 'spring', stiffness: 520, damping: 32, mass: 0.7 },
  settle: { type: 'spring', stiffness: 260, damping: 28, mass: 1 },
  weight: { type: 'spring', stiffness: 180, damping: 26, mass: 1.4 },
  tight: { type: 'spring', stiffness: 700, damping: 40, mass: 0.5 },
} satisfies Record<string, Transition>;

export type SpringName = keyof typeof spring;

/** Named presets as `spring.snap` etc., plus the plain object for iteration. */
export const springs = spring;

/** Opacity-only fallback used whenever reduced motion is on. */
export const reducedTransition: Transition = { duration: 0.12, ease: 'easeOut' };

/**
 * `prefers-reduced-motion` as React state.
 *
 * `useReducedMotion` from `motion` returns a boolean but can be `null` on the
 * very first render; this wrapper normalises that to `false` and keeps the
 * value current when the OS setting changes mid-session.
 */
export function usePrefersReducedMotion(): boolean {
  const motionPreference = useReducedMotion();
  const [systemPreference, setSystemPreference] = useState(false);

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const query = window.matchMedia('(prefers-reduced-motion: reduce)');
    const update = () => setSystemPreference(query.matches);
    update();
    query.addEventListener('change', update);
    return () => query.removeEventListener('change', update);
  }, []);

  return Boolean(motionPreference) || systemPreference;
}

/** The transition to use for a named spring, collapsing to a fade when reduced. */
export function useSpring(name: SpringName): Transition {
  const reduced = usePrefersReducedMotion();
  return reduced ? reducedTransition : spring[name];
}
