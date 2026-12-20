import { useEffect, useState } from 'react';

/**
 * Subscribe to a CSS media query from React.
 *
 * Returns `false` during SSR and on the very first client render, then settles
 * to the real value in an effect — reading `matchMedia` during render would
 * make the first paint differ from the server's and is not worth the flicker it
 * saves on a client-only app.
 */
export function useMediaQuery(query: string): boolean {
  const [matches, setMatches] = useState(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false;
    return window.matchMedia(query).matches;
  });

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const list = window.matchMedia(query);
    const update = (event: MediaQueryListEvent) => setMatches(event.matches);
    setMatches(list.matches);
    list.addEventListener('change', update);
    return () => list.removeEventListener('change', update);
  }, [query]);

  return matches;
}

/** True below the `md` breakpoint — the one place the layout changes shape. */
export function useIsCompact(): boolean {
  return useMediaQuery('(max-width: 767px)');
}
