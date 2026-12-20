import { useEffect } from 'react';

const SUFFIX = 'Rabbit Hole Mapper';

/**
 * Keep `document.title` in step with the view.
 *
 * A client-side route change does not announce itself to a screen reader, so the
 * title is the cheapest signal that the page changed. Passing `null` restores
 * the bare product name.
 */
export function useDocumentTitle(title: string | null | undefined): void {
  useEffect(() => {
    document.title = title && title.trim().length > 0 ? `${title.trim()} · ${SUFFIX}` : SUFFIX;
  }, [title]);
}
