import type { EdgeType, NodeLabel, SourceType } from '@/api/types';

/**
 * The graph's visual vocabulary, in one file.
 *
 * Three rules the rest of the app relies on:
 *
 * - Type is carried by a 3px left border in the type colour, never a filled
 *   background. A dense graph of filled nodes is unreadable.
 * - Contradictions are the only red thing on the canvas. `edgeStroke` returns
 *   `#E5484D` for them at every focus level, and `EdgeView` string-compares
 *   that exact value to decide whether to dash the path — so it must not drift.
 * - Level of detail is an explicit zoom ladder, not ad-hoc opacity.
 */

export type LodBand = 'far' | 'mid' | 'near';

/** Type colours. Desaturated enough to sit on `#0B0B0E` without glowing. */
export const NODE_COLORS: Record<NodeLabel, string> = {
  Topic: '#9EB1FF',
  Source: '#4CC38A',
  Claim: '#E5A03E',
  Person: '#C58AF9',
  Organization: '#4AB8D8',
  Event: '#E0685E',
};

/**
 * A single character per type, drawn at 8px inside a 14px chip. Letters beat
 * pictograms at this size: they stay legible and they match the type label the
 * user reads next to them.
 */
export const NODE_GLYPHS: Record<NodeLabel, string> = {
  Topic: 'T',
  Source: 'S',
  Claim: 'C',
  Person: 'P',
  Organization: 'O',
  Event: 'E',
};

export const SOURCE_TYPE_LABEL: Record<SourceType, string> = {
  article: 'Article',
  reddit: 'Reddit',
  youtube: 'YouTube',
  paper: 'Paper',
};

/** What the zoom chip in the canvas toolbar says at each band. */
export const LOD_LABEL: Record<LodBand, string> = {
  far: 'Overview',
  mid: 'Reading',
  near: 'Detail',
};

/** Human sentence for a band, used as the chip's tooltip. */
export const LOD_HINT: Record<LodBand, string> = {
  far: 'Below 50% zoom: labels hidden, contradiction labels only.',
  mid: '50–80% zoom: labels truncated to one line.',
  near: 'Above 80% zoom: every label, two lines.',
};

/**
 * The zoom ladder. Boundaries are inclusive at the top so a gesture that lands
 * exactly on 0.5 reads as "mid" and does not flicker between bands.
 *
 * The canvas subscribes to this function's *result*, not to the zoom value, so
 * a pinch re-renders the canvas at most twice.
 */
export function lodBand(zoom: number): LodBand {
  if (!Number.isFinite(zoom) || zoom < 0.5) return 'far';
  if (zoom <= 0.8) return 'mid';
  return 'near';
}

/**
 * Edge colour. `focused` is true when the edge touches the current selection;
 * unfocused edges drop a step so the focused subgraph reads first.
 *
 * Contradictions are red unconditionally — this exact string is compared in
 * `EdgeView` to switch on the dash pattern.
 */
export function edgeStroke(type: EdgeType, focused: boolean): string {
  switch (type) {
    case 'contradiction':
      return '#E5484D';
    case 'support':
      return focused ? '#4CC38A' : '#2F6B4C';
    case 'temporal':
      return focused ? '#8B8F98' : '#4A4F57';
    case 'default':
      return focused ? '#5A5F6B' : '#3A3E46';
  }
}

/** Edge weight. Contradictions are the heaviest line on the canvas. */
export function edgeWidth(type: EdgeType, focused: boolean): number {
  switch (type) {
    case 'contradiction':
      return focused ? 2 : 1.6;
    case 'support':
      return focused ? 1.6 : 1.2;
    case 'temporal':
      return focused ? 1.2 : 1;
    case 'default':
      return focused ? 1.2 : 1;
  }
}

/** Colour for a node type, safe for an unknown type arriving over the socket. */
export function nodeColor(type: NodeLabel | string): string {
  return NODE_COLORS[type as NodeLabel] ?? NODE_COLORS.Claim;
}
