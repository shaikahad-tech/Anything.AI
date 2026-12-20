import { Link } from 'react-router-dom';
import type { RabbitHoleResponse } from '@/api/types';
import { formatNumber, relativeTime } from '@/lib/format';
import { StatusPill } from '@/components/ui/pill';
import { IconButton } from '@/components/ui/button';
import { TrashIcon } from '@/components/icons';

export function HoleRow({
  hole,
  onDelete,
  deleting,
}: {
  hole: RabbitHoleResponse;
  onDelete: (hole: RabbitHoleResponse) => void;
  deleting: boolean;
}) {
  return (
    <li className="flex items-center gap-3 border-b border-line py-2">
      <Link
        to={`/holes/${hole.id}`}
        className="group min-w-0 flex-1 rounded-control outline-offset-4"
        aria-label={`Open ${hole.topic}`}
      >
        <span className="block truncate text-dense text-ink transition-colors duration-150 group-hover:text-accent-quiet">
          {hole.topic}
        </span>
        <span className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-micro text-muted">
          <span className="tnum font-mono">{formatNumber(hole.source_count)} sources</span>
          <span aria-hidden="true" className="text-line">
            /
          </span>
          <span className="tnum font-mono">{formatNumber(hole.node_count)} nodes</span>
          <span aria-hidden="true" className="text-line">
            /
          </span>
          <span className="tnum font-mono">{formatNumber(hole.edge_count)} edges</span>
          <span aria-hidden="true" className="text-line">
            /
          </span>
          <span>depth {hole.depth}</span>
          <span aria-hidden="true" className="text-line">
            /
          </span>
          <time dateTime={hole.created_at}>{relativeTime(hole.created_at)}</time>
        </span>
      </Link>
      <StatusPill status={hole.status} />
      <IconButton
        label={`Delete ${hole.topic}`}
        tone="danger"
        onClick={() => onDelete(hole)}
        disabled={deleting}
      >
        <TrashIcon size={14} />
      </IconButton>
    </li>
  );
}
