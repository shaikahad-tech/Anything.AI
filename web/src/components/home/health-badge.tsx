import { useHealth } from '@/hooks/use-health';
import { Tooltip } from '@/components/ui/tooltip';
import { IconButton } from '@/components/ui/button';
import { RefreshIcon } from '@/components/icons';
import { cn } from '@/lib/cn';

/**
 * One dot, one sentence. The detail behind it — service version, auth mode, LLM
 * provider — is in the tooltip and in the accessible description, not in the
 * header's visual weight.
 */
export function HealthBadge() {
  const { state, health, error, refresh } = useHealth();

  const online = state === 'ready';
  // `degraded` means every required subsystem is up and an optional one is not
  // (main.py derives the status); it is still serving, so the dot is not red.
  const degraded = online && health?.status === 'degraded';
  const tone = state === 'loading' ? 'bg-line-bright' : !online ? 'bg-danger' : degraded ? 'bg-warning' : 'bg-success';
  const label =
    state === 'loading'
      ? 'Checking the API'
      : online
        ? `API ${degraded ? 'degraded' : 'online'} · v${health?.version ?? '—'}`
        : 'API unreachable';

  // Everything the old tooltip claimed as a top-level field now lives in
  // `checks` — the endpoint never returned `auth` or `neo4j` at the root.
  const neo4j = health?.checks?.['neo4j']?.ok;
  const llm = health?.llm ?? {};
  const provider =
    typeof llm['provider'] === 'string'
      ? String(llm['provider'])
      : typeof llm['model'] === 'string'
        ? String(llm['model'])
        : null;
  const down = health ? Object.entries(health.checks ?? {}).filter(([, check]) => !check.ok).map(([name]) => name) : [];

  const detail =
    state === 'loading'
      ? 'Contacting the API.'
      : online
        ? `Environment ${health?.environment ?? 'unknown'}, Neo4j ${
            neo4j === undefined ? 'unknown' : neo4j ? 'connected' : 'unavailable'
          }, LLM ${provider ?? 'unknown'}${down.length > 0 ? `, down: ${down.join(', ')}` : ''}.`
        : (error ?? 'The API is unreachable.');

  return (
    <div className="flex items-center gap-2">
      <Tooltip label={detail}>
        <span
          className="flex items-center gap-1.5 rounded-full border border-line px-2 py-0.5 text-micro text-muted"
          tabIndex={0}
          role="status"
          aria-live="polite"
        >
          <span aria-hidden="true" className={cn('size-1.5 rounded-full', tone)} />
          {label}
        </span>
      </Tooltip>
      <IconButton label="Re-check API health" onClick={refresh}>
        <RefreshIcon size={13} />
      </IconButton>
    </div>
  );
}
