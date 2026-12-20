import { useMemo } from 'react';
import type { TimelineEvent } from '@/api/types';
import { useInsightsStore } from '@/store/insights-store';
import { formatDate, formatMonth, formatNumber } from '@/lib/format';
import { EmptyState, ErrorState, SkeletonRows } from '@/components/ui/states';
import { TimelineIcon } from '@/components/icons';
import { Tag } from '@/components/ui/pill';

interface Group {
  key: string;
  label: string;
  events: TimelineEvent[];
}

function groupByMonth(events: TimelineEvent[]): Group[] {
  const groups = new Map<string, Group>();
  for (const event of events) {
    const key = event.date_start ? formatMonth(event.date_start) : 'Undated';
    const group = groups.get(key) ?? { key, label: key, events: [] };
    group.events.push(event);
    groups.set(key, group);
  }
  return [...groups.values()];
}

/** A single span on the rail. The date is the first thing read, so it leads. */
function EventRow({ event, last }: { event: TimelineEvent; last: boolean }) {
  const range =
    event.date_start && event.date_end && event.date_end !== event.date_start
      ? `${formatDate(event.date_start)} → ${formatDate(event.date_end)}`
      : formatDate(event.date_start);

  return (
    <li className="relative flex gap-3 pl-5">
      <span
        aria-hidden="true"
        className="absolute left-[3px] top-[7px] size-1.5 rounded-full border border-line-strong bg-raised"
      />
      {!last ? (
        <span aria-hidden="true" className="absolute left-[6px] top-[16px] bottom-0 w-px bg-line" />
      ) : null}

      <div className="min-w-0 flex-1 pb-4">
        <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
          <time
            dateTime={event.date_start ?? undefined}
            className="tnum font-mono text-micro text-line-bright"
          >
            {range}
          </time>
          {event.claim_ids.length > 0 ? (
            <Tag>
              {formatNumber(event.claim_ids.length)} claim
              {event.claim_ids.length === 1 ? '' : 's'}
            </Tag>
          ) : null}
          {event.source_ids.length > 0 ? (
            <span className="font-mono text-micro text-line-bright">
              {formatNumber(event.source_ids.length)} src
            </span>
          ) : null}
        </div>
        <h3 className="mt-0.5 text-dense font-semibold leading-[20px] text-ink">{event.title}</h3>
        {event.description ? (
          <p className="mt-0.5 max-w-prose text-dense text-muted">{event.description}</p>
        ) : null}
      </div>
    </li>
  );
}

/**
 * The chronological read of a rabbit hole.
 *
 * Events are grouped by month and ordered oldest-first, because a timeline that
 * runs backwards is a list. Undated events are collected at the end rather than
 * being silently dropped.
 */
export function TimelinePanel() {
  const events = useInsightsStore((store) => store.events);
  const state = useInsightsStore((store) => store.timelineState);
  const error = useInsightsStore((store) => store.timelineError);
  const holeId = useInsightsStore((store) => store.holeId);
  const loadTimeline = useInsightsStore((store) => store.loadTimeline);

  const groups = useMemo(() => groupByMonth(events), [events]);

  if (state === 'loading' || state === 'idle') {
    return (
      <div className="mx-auto w-full max-w-[760px] p-4">
        <SkeletonRows rows={3} />
      </div>
    );
  }

  if (state === 'error') {
    return (
      <div className="mx-auto w-full max-w-[760px] p-4">
        <ErrorState
          title="Timeline unavailable"
          message={error ?? 'The timeline could not be loaded.'}
          onRetry={() => {
            if (holeId) void loadTimeline(holeId);
          }}
        />
      </div>
    );
  }

  if (events.length === 0) {
    return (
      <div className="mx-auto w-full max-w-[760px] p-4">
        <EmptyState icon={<TimelineIcon size={18} />} title="No dated events">
          The sources in this rabbit hole do not describe anything the extractor could place on a
          timeline. That is common for conceptual topics — the graph and the conflicts tabs still
          carry the argument.
        </EmptyState>
      </div>
    );
  }

  return (
    <div className="mx-auto flex w-full max-w-[760px] flex-col gap-5 px-4 py-4">
      <p className="text-micro text-muted">
        <span className="tnum font-mono text-ink">{formatNumber(events.length)}</span> events, oldest
        first. Every row cites the claims it was built from.
      </p>
      {groups.map((group) => (
        <section key={group.key} aria-label={group.label} className="flex flex-col gap-2">
          <h2 className="text-heading font-semibold uppercase tracking-[0.02em] text-muted">
            {group.label}
          </h2>
          <ol className="flex flex-col">
            {group.events.map((event, index) => (
              <EventRow
                key={event.id}
                event={event}
                last={index === group.events.length - 1}
              />
            ))}
          </ol>
        </section>
      ))}
    </div>
  );
}
