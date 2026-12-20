import { Component, type ErrorInfo, type ReactNode } from 'react';
import { Button } from '@/components/ui/button';

interface Props {
  children: ReactNode;
}

interface State {
  error: Error | null;
}

/**
 * Last line of defence. A render failure anywhere below this shows a readable
 * screen with a way out instead of a blank document.
 */
export class ErrorBoundary extends Component<Props, State> {
  override state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  override componentDidCatch(error: Error, info: ErrorInfo): void {
    // Kept as a console error on purpose: there is no telemetry endpoint in this app.
    console.error('Unhandled UI error', error, info.componentStack);
  }

  override render(): ReactNode {
    const { error } = this.state;
    if (!error) return this.props.children;

    return (
      <div className="grid min-h-dvh place-items-center bg-base px-4">
        <main id="main" tabIndex={-1} className="w-full max-w-[520px]">
          <div role="alert" className="rounded-card border border-danger/40 bg-danger/5 p-4">
            <h1 className="text-title font-semibold text-ink">The interface stopped responding</h1>
            <p className="mt-2 max-w-[52ch] text-body text-muted">
              Something threw while drawing this screen. Your data is untouched — reload to pick up
              where you were.
            </p>
            <pre className="mt-3 max-h-32 overflow-auto rounded-control border border-line bg-base p-2 font-mono text-micro text-muted">
              {error.message}
            </pre>
            <div className="mt-3 flex items-center gap-2">
              <Button variant="primary" onClick={() => window.location.reload()}>
                Reload the page
              </Button>
              <a
                href="/"
                className="inline-flex h-8 items-center rounded-control border border-line-strong bg-raised px-3 text-dense text-ink transition-colors duration-150 hover:border-line-bright hover:bg-lift"
              >
                Back to rabbit holes
              </a>
            </div>
          </div>
        </main>
      </div>
    );
  }
}
