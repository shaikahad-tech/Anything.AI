import type { Citation } from '@/api/types';
import { cn } from '@/lib/cn';
import { Tooltip } from '@/components/ui/tooltip';

// `Citation.verified` is `resolved AND supports_claim` (api/app/services/rag.py
// `CitationVerdict`), so a false value covers two different failures: the id
// never resolved, or it resolved to a claim that does not bear on the sentence
// it was attached to. The copy says both rather than claiming "not found".
const VERIFIED_LABEL = 'Verified: resolves to a retrieved claim that supports this sentence';
const UNVERIFIED_LABEL =
  'Unverified: the id did not resolve to a retrieved claim, or does not support the sentence it cites';

/**
 * The same citation grammar the RAG service parses back out of an answer:
 * `[claim:<id>]`, `[ claim : <id> ]`, and one marker carrying several ids
 * separated by commas and/or whitespace (`[claim:a, b]`). A single-id regex
 * silently leaves the multi-id form on screen as literal text.
 */
const CITATION_RE = /\[\s*claim\s*:\s*([^\]]+)\]/gi;
const CITATION_ID_SPLIT_RE = /[,\s]+/;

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
  const parts: Array<{ key: string; text: string; ids: string[] }> = [];
  let cursor = 0;
  let match = CITATION_RE.exec(content);

  while (match !== null) {
    const [whole, group] = match;
    if (match.index > cursor) {
      parts.push({ key: `t-${cursor}`, text: content.slice(cursor, match.index), ids: [] });
    }
    const ids = (group ?? '')
      .split(CITATION_ID_SPLIT_RE)
      .map((id) => id.trim())
      .filter((id) => id.length > 0);
    // A marker with no ids is left exactly as the model wrote it.
    parts.push({ key: `c-${match.index}`, text: whole, ids });
    cursor = match.index + whole.length;
    match = CITATION_RE.exec(content);
  }
  if (cursor < content.length) {
    parts.push({ key: `t-${cursor}`, text: content.slice(cursor), ids: [] });
  }

  return (
    <p className="whitespace-pre-line text-dense text-ink">
      {parts.map((part) =>
        part.ids.length > 0
          ? part.ids.map((id) => (
              <CitationChip
                key={`${part.key}-${id}`}
                citation={byId.get(id) ?? { claim_id: id, verified: false, source_url: null }}
              />
            ))
          : part.text.length > 0
            ? <span key={part.key}>{part.text}</span>
            : null,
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
