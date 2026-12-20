import { useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from 'react';
import { useChatStore } from '@/store/chat-store';
import { Button, IconButton } from '@/components/ui/button';
import { Skeleton } from '@/components/ui/states';
import { RefreshIcon, SendIcon, SparkIcon } from '@/components/icons';
import { cn } from '@/lib/cn';
import { AnswerBody, CitationList } from './citation';

const SUGGESTIONS = [
  'What do the sources agree on?',
  'Where do they conflict?',
  'Which claims rest on the weakest source?',
];

export function ChatRail({ holeId }: { holeId: string }) {
  const bind = useChatStore((state) => state.bind);
  const turns = useChatStore((state) => state.turns);
  const pending = useChatStore((state) => state.pending);
  const send = useChatStore((state) => state.send);
  const clear = useChatStore((state) => state.clear);
  const conversationId = useChatStore((state) => state.conversationId);
  const [draft, setDraft] = useState('');
  const scroller = useRef<HTMLDivElement>(null);

  useEffect(() => {
    bind(holeId);
  }, [bind, holeId]);

  useEffect(() => {
    const element = scroller.current;
    if (!element) return;
    const distance = element.scrollHeight - element.scrollTop - element.clientHeight;
    if (distance < 160) element.scrollTop = element.scrollHeight;
  }, [turns.length, pending]);

  const submit = (event?: FormEvent) => {
    event?.preventDefault();
    const message = draft.trim();
    if (message.length === 0 || pending) return;
    setDraft('');
    void send(holeId, message);
  };

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) {
      event.preventDefault();
      submit();
    }
  };

  return (
    <section
      aria-labelledby="chat-heading"
      className="flex min-h-0 flex-1 flex-col border-t border-line"
    >
      <header className="flex items-center justify-between gap-2 px-4 py-2">
        <div className="flex items-center gap-1.5">
          <SparkIcon size={13} className="text-accent-quiet" />
          <h2
            id="chat-heading"
            className="text-meta font-semibold uppercase tracking-[0.02em] text-muted"
          >
            Ask the graph
          </h2>
        </div>
        <div className="flex items-center gap-1">
          {conversationId ? (
            <span className="font-mono text-micro text-line-bright" title="Conversation ID">
              {conversationId.slice(0, 6)}
            </span>
          ) : null}
          <IconButton
            label="Start a new conversation"
            onClick={clear}
            disabled={turns.length === 0 && !pending}
          >
            <RefreshIcon size={13} />
          </IconButton>
        </div>
      </header>

      <div
        ref={scroller}
        className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-4 pb-2"
        role="log"
        aria-live="polite"
        aria-relevant="additions text"
        aria-label="Conversation"
      >
        {turns.length === 0 ? (
          <div className="flex flex-col gap-2 py-1">
            <p className="text-dense text-muted">
              Answers are built from this rabbit hole's claims. Every citation is checked against
              what was actually retrieved, and marked when it fails.
            </p>
            <ul className="flex flex-col items-start gap-1">
              {SUGGESTIONS.map((suggestion) => (
                <li key={suggestion}>
                  <button
                    type="button"
                    onClick={() => {
                      setDraft(suggestion);
                    }}
                    className="rounded-control border border-line px-2 py-1 text-left text-micro text-muted transition-colors duration-150 hover:border-line-bright hover:text-ink"
                  >
                    {suggestion}
                  </button>
                </li>
              ))}
            </ul>
          </div>
        ) : null}

        <ol className="flex flex-col gap-3 py-1">
          {turns.map((turn) => (
            <li key={turn.id} className="flex flex-col gap-1">
              <span className="text-micro uppercase tracking-[0.02em] text-line-bright">
                {turn.role === 'user' ? 'You' : 'Graph answer'}
              </span>
              {turn.role === 'user' ? (
                <p className="whitespace-pre-line text-dense text-ink">{turn.content}</p>
              ) : (
                <div
                  className={cn(
                    'rounded-card border p-2.5',
                    turn.failed ? 'border-danger/40 bg-danger/5' : 'border-line bg-base',
                  )}
                >
                  {turn.failed ? (
                    <p className="text-dense text-danger">{turn.content}</p>
                  ) : (
                    <>
                      <AnswerBody content={turn.content} citations={turn.citations} />
                      <CitationList citations={turn.citations} />
                    </>
                  )}
                </div>
              )}
            </li>
          ))}
        </ol>

        {pending ? (
          <div className="flex flex-col gap-1.5 py-2" aria-live="polite">
            <span className="text-micro uppercase tracking-[0.02em] text-line-bright">
              Reading the graph…
            </span>
            <Skeleton className="h-3 w-full" />
            <Skeleton className="h-3 w-[80%]" />
          </div>
        ) : null}
      </div>

      <form onSubmit={submit} className="border-t border-line px-3 py-2">
        <label htmlFor="chat-input" className="sr-only">
          Ask a question about this rabbit hole
        </label>
        <div className="flex items-end gap-1.5">
          <textarea
            id="chat-input"
            value={draft}
            rows={2}
            maxLength={4000}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={onKeyDown}
            placeholder="Ask about a claim, a source or a conflict"
            className="max-h-32 min-h-[52px] flex-1 resize-none rounded-control border border-line-strong bg-raised px-2 py-1.5 text-[16px] text-ink placeholder:text-muted/70 transition-colors duration-150 hover:border-line-bright focus:border-accent focus:outline-none sm:text-dense"
          />
          <Button
            type="submit"
            variant="primary"
            size="md"
            disabled={pending || draft.trim().length === 0}
            aria-label="Send question"
            className="mb-0.5"
          >
            <SendIcon size={14} />
          </Button>
        </div>
        <p className="mt-1 text-micro text-line-bright">Ctrl/⌘ + Enter to send</p>
      </form>
    </section>
  );
}
