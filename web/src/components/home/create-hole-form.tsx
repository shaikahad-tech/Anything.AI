import { useState, type FormEvent } from 'react';
import { useNavigate } from 'react-router-dom';
import { SOURCE_TYPES, type SourceType } from '@/api/types';
import { useHolesStore } from '@/store/holes-store';
import { Button } from '@/components/ui/button';
import { Checkbox, TextField } from '@/components/ui/field';
import { cn } from '@/lib/cn';

const DEPTHS = [
  { value: 1, label: 'Shallow', hint: 'One hop. A quick scan.' },
  { value: 2, label: 'Standard', hint: 'Follows sources of sources.' },
  { value: 3, label: 'Deep', hint: 'Exhaustive. Slow and expensive.' },
] as const;

const SOURCE_HINTS: Record<SourceType, string> = {
  article: 'News, blogs and reference pages',
  reddit: 'Threads and comment arguments',
  youtube: 'Transcripts from talks and videos',
  paper: 'Preprints and peer-reviewed work',
};

const SOURCE_LABELS: Record<SourceType, string> = {
  article: 'Articles',
  reddit: 'Reddit',
  youtube: 'YouTube',
  paper: 'Papers',
};

export function CreateHoleForm({ onCreated }: { onCreated?: (id: string) => void }) {
  const navigate = useNavigate();
  const create = useHolesStore((state) => state.create);
  const creating = useHolesStore((state) => state.creating);
  const createError = useHolesStore((state) => state.createError);
  const clearError = useHolesStore((state) => state.clearCreateError);

  const [topic, setTopic] = useState('');
  const [depth, setDepth] = useState<number>(2);
  const [sources, setSources] = useState<SourceType[]>(['article']);

  const toggleSource = (type: SourceType, checked: boolean) => {
    setSources((current) => {
      if (checked) return current.includes(type) ? current : [...current, type];
      const next = current.filter((item) => item !== type);
      return next;
    });
    clearError();
  };

  const onSubmit = async (event: FormEvent) => {
    event.preventDefault();
    const trimmed = topic.trim();
    if (trimmed.length < 2 || sources.length === 0) return;
    try {
      const hole = await create({ topic: trimmed, depth, source_types: sources });
      onCreated?.(hole.id);
      navigate(`/holes/${hole.id}`);
    } catch {
      // The store already surfaced the message next to the field.
    }
  };

  const topicError = topic.length > 0 && topic.trim().length < 2 ? 'Use at least two characters.' : undefined;

  return (
    <form
      onSubmit={onSubmit}
      className="rounded-card border border-line bg-surface p-4"
      aria-labelledby="create-heading"
    >
      <h2 id="create-heading" className="sr-only">
        Start a new rabbit hole
      </h2>

      <div className="flex flex-col gap-3">
        <TextField
          id="topic-input"
          label="Topic"
          value={topic}
          onChange={(event) => {
            setTopic(event.target.value);
            clearError();
          }}
          placeholder="e.g. whether intermittent fasting improves metabolic health"
          maxLength={500}
          autoComplete="off"
          error={topicError ?? createError ?? undefined}
          hint="A question works better than a single word — the crawler searches the claim, not the keyword."
        />

        <fieldset className="flex flex-col gap-1.5">
          <legend className="mb-1.5 text-meta text-muted">Crawl depth</legend>
          <div className="grid grid-cols-3 gap-1 rounded-control border border-line bg-base p-1">
            {DEPTHS.map((option) => (
              <label
                key={option.value}
                className={cn(
                  'flex cursor-pointer flex-col gap-0.5 rounded-[4px] px-2 py-1.5 transition-colors duration-150',
                  depth === option.value
                    ? 'bg-accent/15 text-ink'
                    : 'text-muted hover:bg-lift hover:text-ink',
                )}
              >
                <span className="flex items-center gap-1.5">
                  <input
                    type="radio"
                    name="depth"
                    value={option.value}
                    checked={depth === option.value}
                    onChange={() => setDepth(option.value)}
                    className="size-3 appearance-none rounded-full border border-line-strong checked:border-accent checked:bg-accent checked:shadow-[inset_0_0_0_2px_var(--color-base)]"
                  />
                  <span className="text-dense">{option.label}</span>
                </span>
                <span className="pl-[18px] text-micro text-muted">{option.hint}</span>
              </label>
            ))}
          </div>
        </fieldset>

        <fieldset className="flex flex-col gap-2">
          <legend className="mb-1 text-meta text-muted">Where to look</legend>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            {SOURCE_TYPES.map((type) => (
              <Checkbox
                key={type}
                label={SOURCE_LABELS[type]}
                description={SOURCE_HINTS[type]}
                checked={sources.includes(type)}
                onChange={(checked) => toggleSource(type, checked)}
              />
            ))}
          </div>
          {sources.length === 0 ? (
            <p className="text-micro text-warning">Pick at least one source type.</p>
          ) : null}
        </fieldset>

        <div className="flex items-center justify-between gap-3 border-t border-line pt-3">
          <p className="max-w-[46ch] text-micro text-muted">
            The crawl runs in the background. You can watch nodes land on the canvas as they are
            extracted.
          </p>
          <Button
            type="submit"
            variant="primary"
            disabled={creating || topic.trim().length < 2 || sources.length === 0}
          >
            {creating ? 'Starting…' : 'Map this topic'}
          </Button>
        </div>
      </div>
    </form>
  );
}
