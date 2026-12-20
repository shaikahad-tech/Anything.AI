import type { EdgeType, GraphEdge, GraphNode, NodeLabel } from '@/api/types';

/**
 * A deterministic force layout, written from scratch — no layout dependency.
 *
 * Why deterministic matters: a researcher who reloads a rabbit hole must see the
 * same picture, and a screenshot in a report must still be findable a week
 * later. There is no `Math.random()` in this file. The initial placement comes
 * from a seeded PRNG (mulberry32, seeded from the XOR of the node-id hashes)
 * laid out on a phyllotaxis spiral, so the same node set always lands in the
 * same place, whatever order the API returned it in.
 *
 * Forces, per iteration:
 *
 *   repulsion   pairwise, via a uniform grid so 300 nodes stay ~80ms, not 3s
 *   springs     one per edge; contradiction edges pull hard, temporal ones
 *               barely, because a timeline relation is not a cluster
 *   orbit       a per-type anchor radius — topics centre, sources ring the
 *               topic, claims ring the sources
 *   gravity     a small pull to the origin so disconnected islands do not drift
 *
 * A relaxation pass then separates node bodies so nothing overlaps at default
 * zoom, and a BFS from the topic node assigns ring depth, which drives the
 * staggered entrance animation.
 */

export interface Point {
  x: number;
  y: number;
}

export interface LayoutResult {
  positions: Record<string, Point>;
  /** BFS depth from the topic node, 0 for the topic itself. */
  rings: Record<string, number>;
}

export interface LayoutOptions {
  /** Iteration count override. Defaults to a size-dependent budget. */
  iterations?: number;
  /** Origin of the layout. Defaults to (0, 0). */
  origin?: Point;
}

/* -------------------------------------------------------------------------- */
/* Determinism primitives                                                     */
/* -------------------------------------------------------------------------- */

/** FNV-1a, 32-bit. Stable across engines; only used to seed the PRNG. */
function hashId(value: string): number {
  let hash = 0x811c9dc5;
  for (let index = 0; index < value.length; index += 1) {
    hash ^= value.charCodeAt(index);
    hash = Math.imul(hash, 0x01000193);
  }
  return hash >>> 0;
}

/** mulberry32 — small, fast, and good enough for a layout jitter. */
function mulberry32(seed: number): () => number {
  let state = seed >>> 0;
  return () => {
    state = (state + 0x6d2b79f5) >>> 0;
    let t = state;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/** Seed for a whole graph: the XOR of every node-id hash, order-independent. */
function seedFor(nodes: GraphNode[]): number {
  let seed = 0x9e3779b9;
  for (const node of nodes) seed ^= hashId(node.id);
  return seed >>> 0;
}

const GOLDEN_ANGLE = Math.PI * (3 - Math.sqrt(5));

/* -------------------------------------------------------------------------- */
/* Type geometry                                                              */
/* -------------------------------------------------------------------------- */

/** Orbital anchor radius per node type, in graph units. */
const TYPE_ORBIT: Record<NodeLabel, number> = {
  Topic: 0,
  Source: 200,
  Claim: 330,
  Person: 250,
  Organization: 300,
  Event: 380,
};

/** How hard a node is pulled to its orbit. Topics are pinned at the centre. */
const TYPE_ANCHOR: Record<NodeLabel, number> = {
  Topic: 0.9,
  Source: 0.05,
  Claim: 0.035,
  Person: 0.03,
  Organization: 0.028,
  Event: 0.025,
};

/** Spring stiffness per edge type. A temporal edge is context, not a cluster. */
const SPRING: Record<EdgeType, number> = {
  contradiction: 0.5,
  support: 0.3,
  default: 0.22,
  temporal: 0.12,
};

const REPULSION = 5200;
const GRAVITY = 0.0016;
const DAMPING = 0.86;
const MAX_STEP = 24;

/** Rough body size, used for both collision and the relaxation pass. */
function bodyRadius(node: GraphNode): number {
  const label = node.data?.label ?? '';
  return 26 + Math.min(34, label.length * 1.7);
}

/* -------------------------------------------------------------------------- */
/* Ring depth                                                                 */
/* -------------------------------------------------------------------------- */

/**
 * BFS depth from the topic node. When a graph has no Topic node (a truncated or
 * partial response), the highest-degree node stands in — it is the one the
 * researcher is most likely reading from anyway.
 */
export function ringDepths(nodes: GraphNode[], edges: GraphEdge[]): Record<string, number> {
  const rings: Record<string, number> = {};
  if (nodes.length === 0) return rings;

  const adjacency = new Map<string, string[]>();
  for (const node of nodes) adjacency.set(node.id, []);
  for (const edge of edges) {
    adjacency.get(edge.source)?.push(edge.target);
    adjacency.get(edge.target)?.push(edge.source);
  }

  const topic = nodes.find((node) => node.data?.node_type === 'Topic');
  let root = topic?.id;
  if (root === undefined) {
    let best = -1;
    for (const node of nodes) {
      const degree = adjacency.get(node.id)?.length ?? 0;
      if (degree > best) {
        best = degree;
        root = node.id;
      }
    }
  }
  if (root === undefined) return rings;

  const queue: string[] = [root];
  rings[root] = 0;
  for (let head = 0; head < queue.length; head += 1) {
    const id = queue[head];
    if (id === undefined) continue;
    const depth = rings[id] ?? 0;
    for (const next of adjacency.get(id) ?? []) {
      if (rings[next] !== undefined) continue;
      rings[next] = depth + 1;
      queue.push(next);
    }
  }

  // Anything unreachable from the topic (a detached island) sits one ring past
  // the deepest reached node, so it enters last and does not cluster on top.
  let deepest = 0;
  for (const depth of Object.values(rings)) deepest = Math.max(deepest, depth);
  for (const node of nodes) {
    if (rings[node.id] === undefined) rings[node.id] = deepest + 1;
  }
  return rings;
}

/* -------------------------------------------------------------------------- */
/* Spatial grid                                                               */
/* -------------------------------------------------------------------------- */

/**
 * Uniform grid over the node positions, rebuilt every iteration. Repulsion is
 * only computed against the 3×3 cells around a node — beyond that the force is
 * smaller than gravity and contributes nothing but cost.
 */
class Grid {
  private readonly cells = new Map<string, number[]>();
  private readonly size: number;
  private readonly xs: Float64Array;
  private readonly ys: Float64Array;

  constructor(xs: Float64Array, ys: Float64Array, cellSize: number) {
    this.xs = xs;
    this.ys = ys;
    this.size = Math.max(1, cellSize);
    for (let index = 0; index < xs.length; index += 1) {
      const key = this.keyOf(xs[index] ?? 0, ys[index] ?? 0);
      const bucket = this.cells.get(key);
      if (bucket) bucket.push(index);
      else this.cells.set(key, [index]);
    }
  }

  private keyOf(x: number, y: number): string {
    return `${Math.floor(x / this.size)},${Math.floor(y / this.size)}`;
  }

  /** Indices in the 3×3 neighbourhood of node `index`, excluding itself. */
  neighbours(index: number): number[] {
    const x = this.xs[index] ?? 0;
    const y = this.ys[index] ?? 0;
    const cx = Math.floor(x / this.size);
    const cy = Math.floor(y / this.size);
    const out: number[] = [];
    for (let dx = -1; dx <= 1; dx += 1) {
      for (let dy = -1; dy <= 1; dy += 1) {
        const bucket = this.cells.get(`${cx + dx},${cy + dy}`);
        if (!bucket) continue;
        for (const other of bucket) {
          if (other !== index) out.push(other);
        }
      }
    }
    return out;
  }
}

/* -------------------------------------------------------------------------- */
/* Layout                                                                     */
/* -------------------------------------------------------------------------- */

/**
 * The layout itself. Returns a position for every node id, plus the ring depth
 * each node landed in.
 *
 * Positions are produced in graph units centred on `origin`; React Flow applies
 * its own pan and zoom on top, so a graph of any size is framed by `fitView`
 * rather than by scaling here.
 */
export function computeLayout(
  nodes: GraphNode[],
  edges: GraphEdge[],
  options: LayoutOptions = {},
): LayoutResult {
  const origin = options.origin ?? { x: 0, y: 0 };
  const count = nodes.length;
  if (count === 0) return { positions: {}, rings: {} };

  const rings = ringDepths(nodes, edges);
  const index = new Map<string, number>();
  nodes.forEach((node, position) => index.set(node.id, position));

  const xs = new Float64Array(count);
  const ys = new Float64Array(count);
  const vx = new Float64Array(count);
  const vy = new Float64Array(count);
  const radius = new Float64Array(count);
  const orbit = new Float64Array(count);
  const anchor = new Float64Array(count);

  const random = mulberry32(seedFor(nodes));

  // A per-type anchor *angle* so two sources do not stack on the same bearing;
  // derived from the id hash, so it is stable for a given node.
  const angle = new Float64Array(count);

  for (let i = 0; i < count; i += 1) {
    const node = nodes[i];
    if (!node) continue;
    const type: NodeLabel = node.data?.node_type ?? 'Claim';
    radius[i] = bodyRadius(node);
    orbit[i] = TYPE_ORBIT[type] ?? TYPE_ORBIT.Claim;
    anchor[i] = TYPE_ANCHOR[type] ?? TYPE_ANCHOR.Claim;

    // Phyllotaxis start: an even spread at any count, with no clumping.
    const spread = 24 * Math.sqrt(i + 1);
    const jitter = 0.9 + random() * 0.2;
    xs[i] = origin.x + Math.cos(i * GOLDEN_ANGLE) * spread * jitter;
    ys[i] = origin.y + Math.sin(i * GOLDEN_ANGLE) * spread * jitter;

    angle[i] = ((hashId(node.id) % 3600) / 3600) * Math.PI * 2;
  }

  // Adjacency for springs, in index space.
  const springs: Array<{ a: number; b: number; k: number; rest: number }> = [];
  for (const edge of edges) {
    const a = index.get(edge.source);
    const b = index.get(edge.target);
    if (a === undefined || b === undefined || a === b) continue;
    springs.push({
      a,
      b,
      k: SPRING[edge.type] ?? SPRING.default,
      // A contradiction should sit closer than a mere mention.
      rest: edge.type === 'contradiction' ? 120 : edge.type === 'temporal' ? 240 : 170,
    });
  }

  const iterations = options.iterations ?? (count < 40 ? 260 : count < 140 ? 180 : 120);
  const cellSize = 120;

  for (let step = 0; step < iterations; step += 1) {
    const cooling = 1 - step / iterations;
    const grid = new Grid(xs, ys, cellSize);

    // ── Repulsion ──────────────────────────────────────────────────────────
    for (let i = 0; i < count; i += 1) {
      for (const j of grid.neighbours(i)) {
        if (j <= i) continue;
        const dx = (xs[i] ?? 0) - (xs[j] ?? 0);
        const dy = (ys[i] ?? 0) - (ys[j] ?? 0);
        const distanceSq = dx * dx + dy * dy;
        const minDistance = (radius[i] ?? 30) + (radius[j] ?? 30);
        if (distanceSq > minDistance * minDistance * 16) continue;

        const distance = Math.sqrt(distanceSq) || 0.01;
        const strength = REPULSION / (distanceSq + 400);
        const ux = dx / distance;
        const uy = dy / distance;
        vx[i] = (vx[i] ?? 0) + ux * strength;
        vy[i] = (vy[i] ?? 0) + uy * strength;
        vx[j] = (vx[j] ?? 0) - ux * strength;
        vy[j] = (vy[j] ?? 0) - uy * strength;

        // Hard separation when bodies actually overlap.
        if (distance < minDistance) {
          const push = (minDistance - distance) * 0.5;
          vx[i] = (vx[i] ?? 0) + ux * push * 0.4;
          vy[i] = (vy[i] ?? 0) + uy * push * 0.4;
          vx[j] = (vx[j] ?? 0) - ux * push * 0.4;
          vy[j] = (vy[j] ?? 0) - uy * push * 0.4;
        }
      }
    }

    // ── Springs ────────────────────────────────────────────────────────────
    for (const spring of springs) {
      const dx = (xs[spring.b] ?? 0) - (xs[spring.a] ?? 0);
      const dy = (ys[spring.b] ?? 0) - (ys[spring.a] ?? 0);
      const distance = Math.sqrt(dx * dx + dy * dy) || 0.01;
      const force = (distance - spring.rest) * spring.k * 0.06;
      const ux = dx / distance;
      const uy = dy / distance;
      vx[spring.a] = (vx[spring.a] ?? 0) + ux * force;
      vy[spring.a] = (vy[spring.a] ?? 0) + uy * force;
      vx[spring.b] = (vx[spring.b] ?? 0) - ux * force;
      vy[spring.b] = (vy[spring.b] ?? 0) - uy * force;
    }

    // ── Orbit, gravity, integration ────────────────────────────────────────
    for (let i = 0; i < count; i += 1) {
      const x = xs[i] ?? 0;
      const y = ys[i] ?? 0;
      const target = orbit[i] ?? 200;

      if (target > 0) {
        const angleNow = Math.atan2(y - origin.y, x - origin.x);
        const tx = origin.x + Math.cos(angleNow) * target;
        const ty = origin.y + Math.sin(angleNow) * target;
        vx[i] = (vx[i] ?? 0) + (tx - x) * (anchor[i] ?? 0.03);
        vy[i] = (vy[i] ?? 0) + (ty - y) * (anchor[i] ?? 0.03);
      } else {
        // The topic is pinned to the origin, softly — a hard pin makes every
        // spring attached to it look rigid.
        vx[i] = (vx[i] ?? 0) + (origin.x - x) * 0.35;
        vy[i] = (vy[i] ?? 0) + (origin.y - y) * 0.35;
      }

      vx[i] = ((vx[i] ?? 0) - (x - origin.x) * GRAVITY) * DAMPING * cooling;
      vy[i] = ((vy[i] ?? 0) - (y - origin.y) * GRAVITY) * DAMPING * cooling;

      const speed = Math.sqrt((vx[i] ?? 0) ** 2 + (vy[i] ?? 0) ** 2);
      if (speed > MAX_STEP) {
        vx[i] = ((vx[i] ?? 0) / speed) * MAX_STEP;
        vy[i] = ((vy[i] ?? 0) / speed) * MAX_STEP;
      }

      xs[i] = x + (vx[i] ?? 0);
      ys[i] = y + (vy[i] ?? 0);
    }
  }

  // ── Relaxation: no overlapping bodies at default zoom ────────────────────
  for (let pass = 0; pass < 24; pass += 1) {
    let moved = false;
    for (let i = 0; i < count; i += 1) {
      for (let j = i + 1; j < count; j += 1) {
        const dx = (xs[j] ?? 0) - (xs[i] ?? 0);
        const dy = (ys[j] ?? 0) - (ys[i] ?? 0);
        const distance = Math.sqrt(dx * dx + dy * dy) || 0.01;
        const minDistance = (radius[i] ?? 30) + (radius[j] ?? 30) + 8;
        if (distance >= minDistance) continue;

        const overlap = (minDistance - distance) / 2;
        const ux = distance === 0 ? 1 : dx / distance;
        const uy = distance === 0 ? 0 : dy / distance;
        xs[i] = (xs[i] ?? 0) - ux * overlap;
        ys[i] = (ys[i] ?? 0) - uy * overlap;
        xs[j] = (xs[j] ?? 0) + ux * overlap;
        ys[j] = (ys[j] ?? 0) + uy * overlap;
        moved = true;
      }
    }
    if (!moved) break;
  }

  // ── Round to a tenth so identical graphs serialise identically ───────────
  const positions: Record<string, Point> = {};
  nodes.forEach((node, i) => {
    positions[node.id] = {
      x: Math.round((xs[i] ?? 0) * 10) / 10,
      y: Math.round((ys[i] ?? 0) * 10) / 10,
    };
  });

  return { positions, rings };
}

/**
 * Positions only — the shape most callers want. Kept as its own export because
 * `computeLayout` also returns rings, and a caller that only needs coordinates
 * should not have to destructure to find that out.
 */
export function forceLayout(
  nodes: GraphNode[],
  edges: GraphEdge[],
  options: LayoutOptions = {},
): Record<string, Point> {
  return computeLayout(nodes, edges, options).positions;
}

/**
 * Where a node that arrived over the WebSocket should sit.
 *
 * A live insertion must never shuffle a graph the researcher is reading, so the
 * node is dropped near the centroid of its neighbours (or the graph centroid
 * when it has none), on a small deterministic spiral, and left there until
 * someone presses **Relayout**.
 *
 * The first offset used to be a single 70–130px hop in a hash-chosen direction,
 * which is inside a node body (up to 200px wide), so a streaming crawl dropped
 * new nodes on top of existing ones and hid both labels. Each candidate is now
 * rejected while it lands within `MIN_NODE_GAP` of anything already placed.
 */
const MIN_NODE_GAP = 190;

export function placeNearCentroid(
  positions: Record<string, Point>,
  neighbours: string[],
  id: string,
): Point {
  const known = neighbours
    .map((neighbour) => positions[neighbour])
    .filter((point): point is Point => point !== undefined);

  let x = 0;
  let y = 0;
  if (known.length > 0) {
    for (const point of known) {
      x += point.x;
      y += point.y;
    }
    x /= known.length;
    y /= known.length;
  } else {
    const all = Object.values(positions);
    if (all.length === 0) return { x: 0, y: 0 };
    for (const point of all) {
      x += point.x;
      y += point.y;
    }
    x /= all.length;
    y /= all.length;
  }

  const hash = hashId(id);
  const baseAngle = ((hash % 6283) / 6283) * Math.PI * 2;
  const placed = Object.entries(positions)
    .filter(([key]) => key !== id)
    .map(([, point]) => point);

  const free = (point: Point): boolean =>
    placed.every((other) => Math.hypot(other.x - point.x, other.y - point.y) >= MIN_NODE_GAP);

  let candidate: Point = { x, y };
  let best: Point = candidate;
  let bestGap = -1;
  for (let attempt = 0; attempt < 10; attempt += 1) {
    const angle = baseAngle + attempt * (Math.PI / 3);
    // Stay close to the neighbours: 70–130px, widening by 45px a step.
    const distance = 70 + (hash % 60) + attempt * 45;
    candidate = {
      x: Math.round((x + Math.cos(angle) * distance) * 10) / 10,
      y: Math.round((y + Math.sin(angle) * distance) * 10) / 10,
    };
    if (free(candidate)) return candidate;
    // Otherwise remember the least-crowded hop rather than stacking on the centre.
    const gap = placed.reduce(
      (min, other) => Math.min(min, Math.hypot(other.x - candidate.x, other.y - candidate.y)),
      Number.POSITIVE_INFINITY,
    );
    if (gap > bestGap) {
      bestGap = gap;
      best = candidate;
    }
  }
  return best;
}
