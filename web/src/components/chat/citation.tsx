import type { Citation } from '@/api/types';
import { cn } from '@/lib/cn';
import { Tooltip } from '@/components/ui/tooltip';

const VERIFIED_LABEL = 'Verified against the retrieved evidence';
const UNVERIFIED_LABEL = 'Not found in retrieved evidence';

/**
 * An inline citation chip. The verified flag is the API's `citations[].verified`
 * value — the UI never guesses whether a citation holds up.
 */
export function CitationChip({ citation }: { citation: Citation }) {
  const short = citation.claim_id.slice(0, 6);
  const label = citation.verified ? VERIFIED_LABEL : UNVERIFIED_LABEL;
  const className = cn(
    'inline-flex h-[18px] items-center gap-1 rounded-[4px] border px-1 align-[1px] font-mono text-[10px] leading-none',
    citation.verified
      ? 'border-line-strong bg-[#2a2a2a] text-ink'
      : 'border-danger/50 bg-[#2a2a2a] text-danger',
  );

  const dot = (
    <span
      aria-hidden="true"
      className={cn('size-1.5 rounded-full', citation.verified ? 'bg-success' : 'bg-danger')}
    />
  );

  return (
    <Tooltip label={label}>
      {citation.source_url ? (
        <a
          href={citation.source_url}
          target="_blank"
          rel="noopener noreferrer"
          className={className}
          aria-label={`Claim ${short}: ${label}. Opens the source in a new tab.`}
        >
          {dot}
          {short}
        </a>
      ) : (
        <span className={className} aria-label={`Claim ${short}: ${label}`}>
          {dot}
          {short}
        </span>
      )}
    </Tooltip>
  );
}

/** Renders an answer with its `[claim:abc123]` markers replaced by chips. */
export function AnswerBody({ content, citations }: { content: string; citations: Citation[] }) {
  const byId = new Map(citations.map((citation) => [citation.claim_id, citation]));
  const parts: Array<{ key: string; text: string; citation: Citation | null }> = [];
  const pattern = /\[claim:([A-Za-z0-9_-]+)\]/g;
  let cursor = 0;
  let match = pattern.exec(content);

  while (match !== null) {
    const [whole, id] = match;
    if (match.index > cursor) {
      parts.push({ key: `t-${cursor}`, text: content.slice(cursor, match.index), citation: null });
    }
    if (id) {
      parts.push({
        key: `c-${match.index}`,
        text: whole,
        citation: byId.get(id) ?? { claim_id: id, verified: false, source_url: null },
      });
    }
    cursor = match.index + whole.length;
    match = pattern.exec(content);
  }
  if (cursor < content.length) {
    parts.push({ key: `t-${cursor}`, text: content.slice(cursor), citation: null });
  }

  return (
    <p className="whitespace-pre-line text-dense text-ink">
      {parts.map((part) =>
        part.citation ? (
          <CitationChip key={part.key} citation={part.citation} />
        ) : (
          <span key={part.key}>{part.text}</span>
        ),
      )}
    </p>
  );
}

/** The row of claims an answer leaned on, verified or not. */
export function CitationList({ citations }: { citations: Citation[] }) {
  if (citations.length === 0) return null;
  const verified = citations.filter((citation) => citation.verified).length;
  return (
    <div className="mt-2 flex flex-col gap-1.5 border-t border-line pt-2">
      <p className="flex items-center gap-1.5 text-micro text-muted">
        <span className="tnum font-mono text-ink">
          {verified}/{citations.length}
        </span>
        citations verified
      </p>
      <div className="flex flex-wrap items-center gap-1">
        {citations.map((citation) => (
          <CitationChip key={citation.claim_id} citation={citation} />
        ))}
      </div>
    </div>
  );
}
