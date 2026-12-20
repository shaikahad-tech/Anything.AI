# Rabbit Hole Mapper — web

The frontend for Rabbit Hole Mapper: a research instrument for reading a topic as a
graph of claims, sources and contradictions, with a citation-verified chat rail and a
live feed of nodes as they are extracted.

Dark, dense and data-forward. The graph is the hero; everything else is chrome.

## Stack

| Concern | Choice |
| --- | --- |
| Build | Vite 5 + React 18 + TypeScript (strict) |
| Styling | Tailwind 3.4, tokens in `src/index.css` (`--ch-*` channels) mapped in `tailwind.config.ts` |
| State | zustand 5, one store per concern |
| Graph | `@xyflow/react` (React Flow 12), custom nodes and edges |
| Routing | react-router-dom 6 |
| Motion | `motion` (Framer Motion) for panel entrances, CSS for graph choreography |

No component library beyond React Flow. Every control, icon, dialog and meter in
`src/components` is written here.

## Run it

```bash
npm install
cp .env.example .env        # optional; defaults to http://localhost:8000
npm run dev                 # http://localhost:5173
npm run typecheck           # tsc --noEmit
npm run build               # tsc -b && vite build
npm run preview
```

The API base URL comes from `VITE_API_BASE` and falls back to `http://localhost:8000`.
Every request goes to `/api/v1/*`. If `localStorage["rhm_token"]` is set it is sent as
`Authorization: Bearer <token>`; when it is absent the header is omitted and the backend
uses its development user.

## Layout of the source

```
src/
  api/        types.ts (mirror of packages/shared-types), client.ts (typed fetch), ws.ts
  store/      graph, insights (timeline + contradictions + narrative), holes, chat, ui
  hooks/      health poll, workspace data wave, WebSocket, media query, document title
  lib/        force layout, formatting, graph palette + LOD, motion presets, cn
  components/ ui/ (button, field, dialog, splitter, states, credibility, tooltip, pill)
              graph/ timeline/ contradictions/ narrative/ chat/ workspace/ home/
  pages/      home-page, workspace-page, not-found-page
```

## The graph

`src/lib/layout.ts` is a deterministic force layout written from scratch — no layout
dependency:

- A seeded PRNG (mulberry32, seeded from the XOR of the node-id hashes) and a
  phyllotaxis start mean the same graph always produces the same picture.
- Forces: pairwise repulsion, spring attraction along edges (weaker for `temporal`,
  stronger for `contradiction`), a per-type orbital anchor, and a small gravity term.
- A relaxation pass separates node bodies so nothing overlaps at default zoom.
- A BFS from the topic node assigns a ring depth, which drives the staggered entrance.
- Cost: ~13 ms for 12 nodes, ~83 ms for 300. It runs once per graph load, off the
  render path, and is cached in the store.

Nodes inserted live over the WebSocket are placed near the graph centroid and are not
re-laid-out until the user presses **Relayout** — a single insertion must never shuffle
a graph the researcher is reading.

Level of detail is an explicit zoom ladder (`lodBand` in `src/lib/graph-theme.ts`), not
ad-hoc opacity: `< 0.5` hides labels and shows only contradiction edge labels, `0.5–0.8`
truncates labels to one line, `> 0.8` shows everything. The canvas subscribes to the
*band*, not the zoom value, so a pinch gesture re-renders it at most twice.

## Design contract

`docs/DESIGN.md` in the backend repo is authoritative and is followed literally:

- **Surface ladder** — Radix `slateDark` steps 1–12, canvas one step below chrome. No
  grey outside the ladder.
- **One accent** — indigo, interaction and selection only.
- **Type scale** — 20/28 page title, 13/20 section heading (uppercase, 0.02em), 14/22
  body, 13/20 dense, 12/16 meta, 11/14 mono micro. Long-form text caps at 68ch.
- **Radii** — 6px controls, 8px cards, 10px graph nodes. Never mixed.
- **Motion** — springs named `snap` / `settle` / `weight` / `tight`; 180ms focus
  dimming, 220ms panel in, 140ms out, 34ms entrance stagger capped at 560ms, 480ms edge
  draw-on, 400ms arrival pulse. Nothing animates on error messages, claim lists, table
  rows, the splitter during drag, or live-updating numbers.

## Accessibility

- Skip link to `<main id="main">`, focus moved to the new view on client-side routing,
  document title kept in sync.
- One focus indicator for everything: `2px solid #9EB1FF` at `2px` offset, on a token
  checked against every surface it crosses.
- Tabs are a vertical `tablist` with roving tabindex, arrow keys, Home/End and
  `aria-selected`; panels are labelled `tabpanel`s.
- The inspector splitter is a focusable `role="separator"` with `aria-valuenow/min/max`,
  arrow keys (±8px, ±32px with Shift) and Home/End.
- Delete confirmation is a native `<dialog>` via `showModal()`: background inert, Tab
  trapped, Escape closes, focus returns to the trigger, least destructive action focused.
- Graph nodes are focusable; Enter/Space selection from React Flow is synced back into
  the store so the inspector follows the keyboard.
- `prefers-reduced-motion` collapses every animation to opacity at 120ms, removes
  stagger and edge draw-on, and the JS-side springs are skipped via `useReducedMotion`.
- Citation chips carry their verified state in the accessible name, not only the dot
  colour.

## Live feed

`useRabbitHoleSocket` subscribes to `/ws/rabbitholes/{id}?token=…`, buffers frames and
merges them once per animation frame, so a busy crawl produces a handful of renders
rather than one per message. Reconnects use exponential backoff (500ms doubling, capped
at 15s, with jitter), stop on unmount, and detach every handler before closing.

## Notes and deliberate choices

- **Tailwind 3.4, not 4.** Tailwind 4's native compiler could not run inside this
  build sandbox (it exhausted memory during `vite build`), so the token system is
  expressed as CSS custom-property channels plus a `tailwind.config.ts` theme. The
  tokens, scale and naming are identical to the design contract; only the authoring
  surface differs. `hover:` is re-declared under `@media (hover: hover)` so touch
  devices never latch a hover state.
- **No webfont fetch.** Inter is first in the stack but is not downloaded; the system
  fallbacks carry the page with no layout shift and no third-party request.
- **Chat citation chips** use the `#2A2A2A` / `#1F1F1F` pair named in `docs/DESIGN.md`
  §6 for chips, which sits just outside the slate ladder. The more specific instruction
  wins; the values live in one place (`CitationChip`).
- **Export** opens the signed `download_url` the API returns in a new tab. The UI never
  constructs that URL.
