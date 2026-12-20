import { Link } from 'react-router-dom';
import { useDocumentTitle } from '@/hooks/use-document-title';
import { ArrowLeftIcon } from '@/components/icons';

/**
 * A wrong turn on the graph is not an error — it is a dead end with a way back.
 * The page keeps the product's voice and offers exactly one next step.
 */
export default function NotFoundPage() {
  useDocumentTitle('Not found');

  return (
    <main id="main" tabIndex={-1} className="grid min-h-dvh place-items-center bg-base px-4">
      <div className="w-full max-w-[460px]">
        <p className="font-mono text-micro uppercase tracking-[0.02em] text-line-bright">404</p>
        <h1 className="mt-2 text-title font-semibold text-ink">This branch does not exist</h1>
        <p className="mt-2 max-w-prose text-body text-muted">
          The rabbit hole you asked for was deleted, or the link was mistyped. Nothing is lost —
          every hole you have mapped is listed on the home screen.
        </p>
        <Link
          to="/"
          className="mt-4 inline-flex h-8 items-center gap-1.5 rounded-control border border-line-strong bg-raised px-3 text-dense text-ink transition-colors duration-[180ms] ease-out hover:border-line-bright hover:bg-lift"
        >
          <ArrowLeftIcon size={14} />
          Back to rabbit holes
        </Link>
      </div>
    </main>
  );
}
