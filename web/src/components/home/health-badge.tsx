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
  const tone = state === 'loading' ? 'bg-line-bright' : online ? 'bg-success' : 'bg-danger';
  const label =
    state === 'loading'
      ? 'Checking the API'
      : online
        ? `API online · v${health?.version ?? '—'}`
        : 'API unreachable';

  const detail =
    state === 'loading'
      ? 'Contacting the API.'
      : online
        ? `Environment ${health?.environment ?? 'unknown'}, auth ${health?.auth ?? 'unknown'}, Neo4j ${
            health?.neo4j ? 'connected' : 'unavailable'
          }, LLM ${health?.llm ?? 'unknown'}.`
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
