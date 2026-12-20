import { lazy, Suspense, useEffect, useRef } from 'react';
import { Route, Routes, useLocation } from 'react-router-dom';
import HomePage from '@/pages/home-page';
import NotFoundPage from '@/pages/not-found-page';
import { Skeleton } from '@/components/ui/states';

// The graph engine is a heavy chunk; the home route never pays for it.
const WorkspacePage = lazy(() => import('@/pages/workspace-page'));

function RouteFallback() {
  return (
    <div className="flex h-dvh bg-base">
      <div className="w-rail-collapsed shrink-0 border-r border-line bg-surface" />
      <div className="flex min-w-0 flex-1 flex-col">
        <div className="h-9 shrink-0 border-b border-line bg-surface" />
        <div className="grid flex-1 place-items-center">
          <div className="w-[260px]">
            <Skeleton className="h-3 w-20" />
            <Skeleton className="mt-3 h-24 w-full" />
          </div>
        </div>
      </div>
    </div>
  );
}

/** SPA navigation keeps focus where it was; move it to the new view's main. */
function RouteFocus() {
  const { pathname } = useLocation();
  const first = useRef(true);

  useEffect(() => {
    if (first.current) {
      first.current = false;
      return;
    }
    window.scrollTo({ top: 0 });
    const main = document.getElementById('main');
    main?.focus({ preventScroll: true });
  }, [pathname]);

  return null;
}

export default function App() {
  return (
    <>
      <a href="#main" className="skip-link">
        Skip to main content
      </a>
      <RouteFocus />
      <Suspense fallback={<RouteFallback />}>
        <Routes>
          <Route path="/" element={<HomePage />} />
          <Route path="/holes/:id" element={<WorkspacePage />} />
          <Route path="*" element={<NotFoundPage />} />
        </Routes>
      </Suspense>
    </>
  );
}
