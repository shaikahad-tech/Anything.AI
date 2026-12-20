import { useCallback, useEffect, useState } from 'react';
import { useParams } from 'react-router-dom';
import { api } from '@/api/client';
import type { ExportFormat } from '@/api/types';
import { useDocumentTitle } from '@/hooks/use-document-title';
import { useMediaQuery } from '@/hooks/use-media-query';
import { useRabbitHoleSocket } from '@/hooks/use-rabbit-hole-socket';
import { useWorkspaceData } from '@/hooks/use-workspace-data';
import { useGraphStore } from '@/store/graph-store';
import { useInsightsStore } from '@/store/insights-store';
import { useUiStore, INSPECTOR_MIN, INSPECTOR_MAX } from '@/store/ui-store';
import { formatNumber, truncate } from '@/lib/format';
import { GraphCanvas } from '@/components/graph/graph-canvas';
import { ChatRail } from '@/components/chat/chat-rail';
import { ContradictionsPanel } from '@/components/contradictions/contradictions-panel';
import { TimelinePanel } from '@/components/timeline/timeline-panel';
import { NarrativePanel } from '@/components/narrative/narrative-panel';
import { NavRail, panelId, tabId } from '@/components/workspace/nav-rail';
import { Inspector } from '@/components/workspace/inspector';
import { Splitter } from '@/components/ui/splitter';
import { Button, IconButton } from '@/components/ui/button';
import { StatusPill } from '@/components/ui/pill';
import { EmptyState, ErrorState, Skeleton } from '@/components/ui/states';
import { DownloadIcon, PanelIcon, SparkIcon } from '@/components/icons';
import { cn } from '@/lib/cn';
import NotFoundPage from './not-found-page';

const EXPORTS: Array<{ format: ExportFormat; label: string }> = [
  { format: 'json', label: 'JSON' },
  { format: 'obsidian', label: 'Obsidian' },
  { format: 'pdf', label: 'PDF' },
];

function WorkspaceSkeleton() {
  return (
    <div className="flex h-dvh bg-base">
      <div className="w-rail-collapsed shrink-0 border-r border-line bg-surface" />
      <div className="flex min-w-0 flex-1 flex-col">
        <div className="h-11 shrink-0 border-b border-line bg-surface" />
        <div className="grid flex-1 place-items-center">
          <div className="w-[300px]">
            <Skeleton className="h-3 w-24" />
            <Skeleton className="mt-3 h-32 w-full" />
            <Skeleton className="mt-2 h-3 w-40" />
          </div>
        </div>
      </div>
    </div>
  );
}

/**
 * The workspace: one rabbit hole, read four ways.
 *
 * The graph is the hero and stays mounted while the other tabs are shown, so a
 * researcher's pan and zoom survive a trip to the timeline and back. The socket
 * feed merges into the graph store once per painted frame; the inspector
 * follows the selection whether it came from a click or the keyboard.
 */
export default function WorkspacePage() {
  const { id } = useParams<{ id: string }>();
  const { state, hole, error, reload } = useWorkspaceData(id);
  useDocumentTitle(hole?.topic ?? 'Rabbit hole');

  const tab = useUiStore((store) => store.tab);
  const narrativeOpen = useUiStore((store) => store.narrativeOpen);
  const setNarrativeOpen = useUiStore((store) => store.setNarrativeOpen);
  const inspectorWidth = useUiStore((store) => store.inspectorWidth);
  const setInspectorWidth = useUiStore((store) => store.setInspectorWidth);
  const chatOpen = useUiStore((store) => store.chatOpen);
  const toggleChat = useUiStore((store) => store.toggleChat);

  const nodeCount = useGraphStore((store) => store.nodes.length);
  const edgeCount = useGraphStore((store) => store.edges.length);
  const applyEvents = useGraphStore((store) => store.applyEvents);
  const contradictionsTotal = useInsightsStore((store) => store.contradictionsTotal);
  const eventCount = useInsightsStore((store) => store.events.length);

  const wide = useMediaQuery('(min-width: 900px)');
  const { status: socketStatus } = useRabbitHoleSocket(id ?? null, applyEvents);

  const [exporting, setExporting] = useState<ExportFormat | null>(null);
  const [exportError, setExportError] = useState<string | null>(null);

  useEffect(() => {
    // A new hole starts on the graph with the write-up closed.
    setNarrativeOpen(false);
  }, [id, setNarrativeOpen]);

  const runExport = useCallback(
    async (format: ExportFormat) => {
      if (!id) return;
      setExporting(format);
      setExportError(null);
      try {
        const response = await api.exportHole(id, format);
        // The API owns the URL and its signature; the UI never builds one.
        window.open(response.download_url, '_blank', 'noopener,noreferrer');
      } catch (caught) {
        setExportError(caught instanceof Error ? caught.message : 'The export could not be started.');
      } finally {
        setExporting(null);
      }
    },
    [id],
  );

  if (state === 'missing') return <NotFoundPage />;
  if (state === 'loading' && !hole) return <WorkspaceSkeleton />;

  if (state === 'error') {
    return (
      <main id="main" tabIndex={-1} className="grid min-h-dvh place-items-center bg-base px-4">
        <div className="w-full max-w-[460px]">
          <ErrorState
            title="This rabbit hole did not load"
            message={error ?? 'The workspace could not be opened.'}
            onRetry={reload}
          />
        </div>
      </main>
    );
  }

  return (
    <div className="flex h-dvh overflow-hidden bg-base">
      <NavRail
        counts={{
          graph: nodeCount,
          timeline: eventCount,
          contradictions: contradictionsTotal,
        }}
      />

      <main id="main" tabIndex={-1} className="flex min-w-0 flex-1 flex-col">
        <header className="flex h-11 shrink-0 items-center justify-between gap-3 border-b border-line bg-surface px-3">
          <div className="flex min-w-0 items-center gap-2">
            <h1 className="truncate text-dense font-semibold text-ink" title={hole?.topic}>
              {truncate(hole?.topic ?? 'Rabbit hole', 72)}
            </h1>
            {hole ? <StatusPill status={hole.status} /> : null}
          </div>

          <div className="flex shrink-0 items-center gap-1.5">
            <span className="tnum hidden font-mono text-micro text-line-bright sm:inline">
              {formatNumber(nodeCount)} nodes · {formatNumber(edgeCount)} edges ·{' '}
              {formatNumber(contradictionsTotal)} conflicts
            </span>
            <span
              className={cn(
                'hidden items-center gap-1 rounded-full border border-line px-1.5 py-0.5 text-[10px] leading-[12px] md:inline-flex',
                socketStatus === 'open' ? 'text-success' : 'text-muted',
              )}
              title={`Live feed: ${socketStatus}`}
            >
              <span
                aria-hidden="true"
                className={cn(
                  'size-1 rounded-full',
                  socketStatus === 'open' ? 'bg-success' : 'bg-line-bright',
                )}
              />
              {socketStatus === 'open' ? 'live' : socketStatus}
            </span>

            {EXPORTS.map((option) => (
              <Button
                key={option.format}
                size="sm"
                variant="ghost"
                disabled={exporting !== null}
                onClick={() => void runExport(option.format)}
                aria-label={`Export this rabbit hole as ${option.label}`}
              >
                {option.format === 'json' ? <DownloadIcon size={12} /> : null}
                {exporting === option.format ? '…' : option.label}
              </Button>
            ))}

            <IconButton
              label={chatOpen ? 'Hide the chat rail' : 'Show the chat rail'}
              onClick={toggleChat}
              aria-pressed={chatOpen}
            >
              <PanelIcon size={13} />
            </IconButton>
            <IconButton
              label={narrativeOpen ? 'Close the write-up' : 'Open the write-up'}
              onClick={() => setNarrativeOpen(!narrativeOpen)}
              aria-pressed={narrativeOpen}
            >
              <SparkIcon size={13} />
            </IconButton>
          </div>
        </header>

        {exportError ? (
          <p role="alert" className="border-b border-danger/40 bg-danger/5 px-3 py-1 text-micro text-danger">
            {exportError}
          </p>
        ) : null}

        <div className="flex min-h-0 flex-1">
          <div className="flex min-w-0 flex-1 flex-col">
            <div
              role="tabpanel"
              id={panelId(tab)}
              aria-labelledby={tabId(tab)}
              tabIndex={0}
              className="relative min-h-0 flex-1 overflow-hidden bg-canvas"
            >
              {/* Kept mounted so pan and zoom survive a tab switch. */}
              <div className={cn('absolute inset-0', tab !== 'graph' && 'hidden')}>
                <GraphCanvas />
              </div>
              {tab === 'timeline' ? (
                <div className="absolute inset-0 overflow-y-auto bg-base">
                  <TimelinePanel />
                </div>
              ) : null}
              {tab === 'contradictions' ? (
                <div className="absolute inset-0 overflow-y-auto bg-base">
                  <ContradictionsPanel />
                </div>
              ) : null}
            </div>

            {chatOpen && hole ? (
              <div className="flex h-[42%] min-h-[180px] max-h-[380px] shrink-0 flex-col border-t border-line bg-surface">
                <ChatRail holeId={hole.id} />
              </div>
            ) : null}
          </div>

          {wide ? (
            <Splitter
              value={inspectorWidth}
              min={INSPECTOR_MIN}
              max={INSPECTOR_MAX}
              onChange={setInspectorWidth}
              label="Resize the inspector"
            />
          ) : null}

          {wide ? (
            narrativeOpen ? (
              <aside
                aria-label="Write-up"
                className="flex min-h-0 shrink-0 flex-col overflow-y-auto border-l border-line bg-surface"
                style={{ width: inspectorWidth }}
              >
                {hole ? (
                  <NarrativePanel holeId={hole.id} />
                ) : (
                  <EmptyState title="No rabbit hole">Open a rabbit hole to write it up.</EmptyState>
                )}
              </aside>
            ) : (
              <Inspector hole={hole} width={inspectorWidth} />
            )
          ) : null}
        </div>
      </main>
    </div>
  );
}
