# Design & Motion Specification — Rabbit Hole Mapper

This is the visual contract for `web/`. It exists so the interface reads as a
serious research instrument rather than a demo. Every value here is either lifted
from a public design system or backed by a cited source — nothing is invented for
its own sake.

**Status.** This file is a *specification*, not a description of every pixel in the
current build. `web/` contains a Vite + React + TypeScript app (`web/src/`) that
implements this contract where it is checked in code:

- the graph canvas uses `@xyflow/react` with `colorMode="dark"`, `minZoom={0.25}`,
  `maxZoom={1.6}` and a `MiniMap` (`web/src/components/graph/graph-canvas.tsx`);
- the splitter is a real `role="separator"` control with `aria-valuenow/min/max`
  and keyboard handling (`web/src/components/ui/splitter.tsx`);
- citation chips read the API's `citations[].verified` flag and colour their dot
  `success` / `danger` from it (`web/src/components/chat/citation.tsx`);
- `prefers-reduced-motion` is honoured both in CSS and as React state
  (`web/src/index.css`, `web/src/lib/motion.ts`);
- the surface ladder, accent and semantic colours are defined in
  `web/tailwind.config.ts` and `web/src/index.css`.

Where this document and the code disagree, the code is the product and this file is
the bug. The Radix step numbers and the external links are provenance for the
palette and the motion timings; they are not claims about this repository.

---

## 1. Surface ladder

Dark mode needs a *ladder*, not one background colour with arbitrary greys. The
ladder below is the Radix `slateDark` scale, which is built for exactly this: each
step has one documented use case (Radix Colors, "Use cases" —
https://www.radix-ui.com/colors/docs/palette-composition/understanding-the-scale).
Values are taken from `radix-ui/design-system/colors-dark.ts`.

| Token | Hex | Radix step | Use |
|---|---|---|---|
| `bg` | `#111113` | slate1 | app background, canvas void |
| `surface` | `#18191b` | slate2 | panels, sidebar, chat rail |
| `surface-raised` | `#212225` | slate3 | cards, node bodies, inputs |
| `surface-hover` | `#272a2d` | slate4 | hover on raised surfaces |
| `surface-active` | `#2e3135` | slate5 | selected / pressed |
| `border-subtle` | `#363a3f` | slate6 | non-interactive separators |
| `border` | `#43484e` | slate7 | interactive borders, focus rings |
| `border-strong` | `#5a6169` | slate8 | hovered borders |
| `text-muted` | `#afb3ba` | slate11 | secondary text (APCA ≥ 60) |
| `text` | `#edeef0` | slate12 | primary text (APCA ≥ 90) |

Rule: never introduce a grey outside this ladder. If a shade is missing, pick the
nearest step rather than mixing a new hex.

### Canvas layer

The graph pane sits one step below the panels so it reads as a distinct space
rather than more chrome:

| Token | Hex | Use |
|---|---|---|
| `bg-canvas` | `#0B0B0E` | React Flow pane |
| `bg-surface` | `#111113` | sidebars, chat rail, inspector |
| `bg-raised` | `#18191b` | cards, node fill, popovers |
| `bg-overlay` | `#212225` | hover row, active tab |

### Accent

Single accent, used only for interaction affordances and selection — never for
decoration. Values are Radix `indigoDark`.

- `accent` `#3E63DD` (indigoDark 9)
- `accent-hover` `#5472E4` (indigoDark 10)
- `accent-quiet` `#9EB1FF` (indigoDark 11 — accent text, citation chips)
- `accent-wash` `rgba(62,99,221,0.12)` (selection fill)
- `accent-ring` `rgba(62,99,221,0.35)` (focus ring)

Keep accent under roughly 5% of pixels; everything else is the grey ladder.

### Semantic

Contradiction is the product's headline signal, so it gets the only warm colour in
the palette.

- `danger` `#E5484D` — contradiction edges, unresolved conflict
- `warning` `#FFB224` — low credibility, truncated data
- `success` `#30A46C` — verified citation

---

## 2. Typography

- UI: `Inter, ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif`
- Mono (IDs, claim refs, scores): `ui-monospace, "SF Mono", "JetBrains Mono", Menlo, monospace`
- Tabular numerals everywhere a number can change: `font-variant-numeric: tabular-nums`.

| Role | Size / line-height | Weight | Tracking |
|---|---|---|---|
| Page title | 20 / 28 | 600 | -0.01em |
| Section heading | 13 / 20 | 600 | 0.02em, uppercase |
| Body | 14 / 22 | 400 | 0 |
| Dense body (panels) | 13 / 20 | 400 | 0 |
| Meta / label | 12 / 16 | 500 | 0.01em |
| Micro (claim IDs) | 11 / 14 | 500 | 0.02em, mono |

Long-form text (narrative, chat answers) caps at `68ch`. Dense tables and claim
lists do not cap — they are scanned, not read.

---

## 3. Layout

Three-pane workspace, the convention in tools of this class:

```
┌──────────┬──────────────────────────────┬──────────────┐
│ nav 240  │  canvas (flex)               │ inspector 320│
└──────────┴──────────────────────────────┴──────────────┘
```

- Nav rail: `240px`, collapses to `56px` icon rail below `1280px`.
- Inspector / chat rail: `320px`, resizable `280–480px`, remembers width.
- Splitter: `1px` visible line in `border-subtle` with an 8px hit area
  (`::before { inset: 0 -8px }`), cursor `col-resize`, no animation on drag.
  Accessible per WAI-ARIA: `role="separator"`, focusable, `aria-valuenow/min/max`,
  arrow keys to move, Home/End for the extremes.
- Panel padding: `16px`. Section gap: `24px`. Row height in dense lists: `32px`.
- Radius: `6px` controls, `8px` cards, `10px` graph nodes. Consistent, never mixed.

Density discipline: one accent per screen, borders instead of shadows, and no
background fills on hover — a border change and a one-step surface lift is enough.

---

## 4. Motion

The governing rule, from practice write-ups on Motion choreography: **total
choreography stays under ~600–700ms**, and stagger is what separates "animated"
from "designed" — 60ms reads as deliberate, 200ms reads as slow, 20ms is
invisible (https://www.seefun.dev/blog/motion-tuned-ui.md,
https://byteorbit.tech/blog/framer-motion-choreography).

### Spring presets (Motion for React)

Use springs, not duration easings, for anything the user can interrupt
(hover, drag, layout). Named once, reused everywhere.

| Preset | Parameters | Use |
|---|---|---|
| `snap` | `stiffness: 450, damping: 38` | buttons, toggles, tab indicator |
| `settle` | `stiffness: 260, damping: 24` | panels, cards, inspector slide |
| `weight` | `stiffness: 120, damping: 20, mass: 1.2` | node drag release, drawer |
| `tight` | `stiffness: 500, damping: 35` | hover affordances, tooltips |

Source for the tier values: https://www.seefun.dev/blog/motion-tuned-ui.md and
https://byteorbit.tech/blog/framer-motion-choreography

### The five moments worth animating

1. **Graph first paint — node entrance.** Nodes fade + scale from `0.94` to `1`
   with a stagger of `30–40ms` in radial order from the centre
   (`stagger(n, { from: "center" })`, https://motion.dev/docs/stagger). Cap the
   whole entrance at `700ms`: for more than ~20 nodes, stagger by *ring* (depth
   from centre) rather than per node.
2. **Edge draw-on.** Set both `strokeDasharray` and `strokeDashoffset` to the
   path length from `path.getTotalLength()`, then animate `strokeDashoffset` to
   `0` over `400–600ms` with an 8–12ms per-edge delay. Animate the offset only,
   never the dasharray. Start after both endpoint nodes have entered, and only
   for newly added edges.
3. **Focus dimming.** Selecting a node is the core interaction. Non-neighbours
   drop to `opacity 0.25` and their edges to `border-subtle`; the focused node's
   edges go to full `text` colour and are the only ones marked `animated`
   (the pattern used in real React Flow graph views, e.g.
   https://github.com/shubhampawar4841/contextos/blob/main/frontend/src/routes/graph.tsx).
   Animate the transition with `settle` over `180ms` — fast enough to feel
   instant, slow enough to track.
4. **Live graph updates.** When a WS `node_added` arrives, the new node enters
   with the same scale+fade and a `400ms` accent-ring pulse, once. Never re-run
   the full layout on a single insertion; place the node near its source and let
   the layout settle on the next explicit relayout.
5. **Inspector / chat panel.** Slide in from the right with `settle`, `220ms`.
   Content inside staggers `40ms`. Exit is faster — `140ms` — because the user
   has already moved on.

### Never animate

- Error and validation messages. Motion makes an error read as less serious.
- Dense claim lists and table rows. Stagger the section heading, not the rows.
- Anything on every scroll into view more than once (`viewport={{ once: true }}`).
- The splitter during drag.
- Numbers that update live (claim counts, confidence) — they should tick, not
  slide.

### Reduced motion

Wrap all of the above in `prefers-reduced-motion`: drop to opacity-only
transitions at `120ms`, disable stagger, keep focus dimming instant. This is not
optional.

---

## 5. Graph canvas specifics

- React Flow with `colorMode="dark"`, `proOptions={{ hideAttribution: true }}`,
  `minZoom={0.25}`, `maxZoom={1.6}`, `fitView` with `padding: 0.2`.
- Node body: `surface-raised`, `1px` border in the type colour at `40%` opacity,
  radius `10px`, `padding 8px 12px`, max width `200px`, label clamped to two lines.
- Node type is carried by a `3px` left border in the type colour, not by a filled
  background. Filled nodes make a dense graph unreadable.
- Selected node: `accent` border + `accent-ring` box-shadow + `scale(1.02)`.
- Edge default: `rgba(226,232,240,0.28)`, `1.25px`. Focused: `rgba(237,238,240,0.9)`,
  `1.75px`. Contradiction: `danger`, `1.75px`, animated, closed arrowhead.
- Active edge animation uses React Flow's built-in look: `strokeDasharray: 5` plus
  `dashdraw 0.5s linear infinite` with keyframes `from { stroke-dashoffset: 10 }`.
- **Level-of-detail ladder**, applied as explicit zoom bands rather than ad-hoc
  opacity rules:
  | Zoom | Behaviour |
  |---|---|
  | `< 0.5` | node labels hidden, edges 1px, only contradiction edges labelled |
  | `0.5–0.8` | node labels truncated to one line, edge labels hidden |
  | `> 0.8` | full labels, edge labels visible |
- Contradiction labels carry the rationale on hover in a tooltip, not on the edge.
- Background: `dots`, gap `20`, colour `#22262b`. No grid lines.
- Minimap: `surface` background, `border-subtle` border, node colour by type,
  hidden below `768px` viewport width.

## 6. Confidence and credibility

Do not render credibility as a bare number. Use a 3-segment bar plus the numeric
value in mono, with the segments coloured by band (`< 0.4` danger, `< 0.7`
warning, else success). The same component is reused in the contradiction cards,
the source list, and the inspector so the encoding is learned once.

Citations in chat answers render as inline chips: `[claim:abc123]` becomes an
18px-tall, 4px-radius chip on `#2A2A2A` over a `#1F1F1F` base, mono, showing the
first 6 chars of the ID, with a `success` dot when the citation was verified
against the retrieved set and a `danger` dot with a "not found in retrieved
evidence" tooltip when it was not. The verified flag comes from the API's
`citations[].verified` field — it is not a UI guess.

Show the distribution, not a verdict: a single aggregate score hides disagreement,
which is the thing this product exists to surface.
