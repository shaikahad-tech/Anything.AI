# Rabbit Hole Mapper — Architecture Reference

> This file describes the system as it is implemented in this repository. Where a
> decision is aspirational or only partly built, the gap is stated rather than
> implied. Every claim below is traceable to a file path; commands were run against
> this checkout.

---

## 1. Locked-In Decisions

| Decision | Choice | Rationale |
|---|---|---|
| Orchestration | **Celery + Redis** | Temporal adds ops overhead; Celery retry/backoff/chord covers the pipeline's needs |
| Auth scope | **Multi-tenant SaaS** from day 1 | Multiplayer + billing require it; Clerk for JWT auth |
| Hosting | **Docker Compose (dev) → Fly.io (prod)** | Avoids k8s overhead until load demands it. `deploy/*.fly.toml` are the only hosting configs in the tree |
| LLM routing | **Fast model for bulk extraction, quality model for contradiction + synthesis** | Best quality/cost; provider-agnostic over plain HTTP (`rhm_llm_client`), no vendor SDK |
| Vector DB | **Qdrant** | Better production filtering than pgvector at this scale. Called over REST (`httpx`), not the SDK |
| Graph DB | **Neo4j 5.20 community + APOC** | Native graph + full-text indexes. **GDS is not installed**, and APOC is restricted to an explicit allowlist (`apoc.help`, `apoc.meta.*`, `apoc.text.*`, `apoc.coll.*`, `apoc.map.*`, `apoc.periodic.*`) — `apoc.load.*` and `apoc.cypher.run*` are deliberately excluded |

---

## 2. System Architecture

```
                              ┌─────────────────────┐
                              │   Browser Extension   │
                              └──────────┬───────────┘
                                         │
┌──────────────┐    ┌──────────────────┴──────────────────┐
│   Frontend    │◄──►│            API Gateway (FastAPI)      │
│ React+ReactFlow│    │  auth · rate limiting · WS hub        │
└──────────────┘    └───────┬───────────────────┬───────────┘
                            │                   │
                  ┌─────────▼────────┐  ┌───────▼─────────┐
                  │ Ingestion         │  │  RAG / Chat      │
                  │ Orchestrator      │  │  Service         │
                  │ (Celery chord DAG)│  └───────┬─────────┘
                  └───┬────┬────┬────┘          │
          ┌───────────┘    │    └───────────┐    │
   ┌──────▼─────┐  ┌──────▼─────┐  ┌────────▼───┐│
   │  Crawler    │  │ Extraction │  │ Contradiction││
   │  Workers    │  │  Service   │  │   Engine     ││
   │ (per-source)│  │ (NER+LLM)  │  │ (LLM adjud.) ││
   └──────┬─────┘  └──────┬─────┘  └────────┬─────┘│
          │               │                  │      │
          └───────┬───────┴───────┬──────────┘      │
                  │               │                 │
           ┌──────▼──────┐ ┌──────▼──────┐   ┌──────▼──────┐
           │   Neo4j     │ │   Qdrant    │   │  PostgreSQL  │
           │ (graph)     │ │ (vectors)   │   │ (app state)  │
           └─────────────┘ └─────────────┘   └─────────────┘

   Cross-cutting: Redis (broker db1, results db2, pub/sub fanout db0) · S3/MinIO (raw blobs)
   Observability: Prometheus + Grafana (prod compose) · Sentry · OpenTelemetry
```

`LANGFUSE_SECRET_KEY` / `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_HOST` exist in
`api/app/config.py` but nothing reads them and no exporter is installed; Langfuse is
**not** part of the running stack.

---

## 3. Repository Layout

The layout is flat. An earlier revision of this document described an `apps/`
tree; that directory never existed, and every Docker Compose path pointed at it.

```
<repo root>/
├── api/                       # FastAPI gateway
│   ├── app/
│   │   ├── main.py            # app factory, lifespan, health probes, error handlers
│   │   ├── config.py          # Settings + production guards
│   │   ├── auth.py            # Clerk JWT (iss verified, azp bound to CORS_ORIGINS)
│   │   ├── celery_client.py   # dispatch-by-name producer
│   │   ├── deps.py            # service wiring, user upsert
│   │   ├── pubsub.py          # Redis fanout for WebSockets
│   │   ├── metrics.py         # Prometheus registry + record_* helpers
│   │   ├── telemetry.py       # OpenTelemetry setup
│   │   ├── db/                # postgres, neo4j_client, ORM models
│   │   ├── routers/           # one file per resource (+ ws.py)
│   │   ├── services/          # graph, retrieval, rag, narrator, export, ingestion
│   │   └── middleware/        # rate limiting
│   ├── alembic/               # migrations (001, 002, 003 — head is 003)
│   ├── Dockerfile
│   └── requirements.txt       # the single source of truth for API deps
├── workers/                   # Celery workers
│   └── workers/
│       ├── celery_app.py      # queues, time limits, retry annotations, beat
│       ├── pipeline.py        # the chord DAG (entry point) + sweep/reconcile
│       ├── tasks/             # one module per pipeline stage
│       └── utils/             # vector (Qdrant REST), s3, db, pubsub
├── packages/
│   ├── shared-types/          # rhm_shared_types — the API contract
│   ├── llm-client/            # rhm_llm_client — provider-agnostic chat + embeddings
│   ├── llm-prompts/           # rhm_llm_prompts — versioned templates
│   └── graph-schema/          # constraints.cypher + init_schema.py
├── web/                       # React + TypeScript frontend (Vite, @xyflow/react)
├── extension/                 # Chrome MV3 browser extension
├── eval/                      # offline retrieval evaluation harness + its tests
├── tests/                     # pytest — no external services required
├── infra/
│   ├── docker/                # docker-compose.yml (dev), docker-compose.prod.yml
│   ├── prometheus/            # prometheus.yml, alerts.yml, alerts.todo.yml
│   └── grafana/               # provisioning + dashboards/rhm-overview.json
├── deploy/                    # api.fly.toml, worker.fly.toml, RUNBOOK.md
├── scripts/                   # smoke.sh, backup.sh, restore.sh
├── docs/                      # this file, DESIGN.md
└── .github/workflows/ci.yml
```

All three Python packages under `packages/` are installable, and the API imports all
three (`rhm_shared_types`, `rhm_llm_client`, `rhm_llm_prompts`), so all three must be
installed:

```bash
pip install -e packages/shared-types -e packages/llm-client -e packages/llm-prompts
```

---

## 4. Service Responsibilities

| Service | File(s) | Responsibility |
|---|---|---|
| API Gateway | `api/app/main.py` | Auth, routing, health probes, WebSocket fanout |
| Ingestion Orchestrator | `services/ingestion.py`, `workers/workers/pipeline.py` | Topic → query expansion → Celery chord fan-out |
| Crawler Workers | `workers/workers/tasks/crawl_*.py` | One per source type, isolated failure domains |
| Extraction Service | `tasks/extraction.py` | Chunk → NER → LLM claims → Neo4j + Qdrant |
| Contradiction Engine | `tasks/contradiction.py` | Similarity cluster → LLM adjudication → CONTRADICTS edges |
| Timeline Engine | `tasks/timeline.py` | Temporal extraction → Event nodes + PRECEDES edges |
| Credibility Service | `tasks/credibility.py` | Domain reputation + source type scoring |
| Graph Service | `services/graph.py` | Neo4j read/write, provenance enforcement |
| Retrieval | `services/retrieval.py` | Dense (Qdrant REST) + lexical (Neo4j full-text) arms, optional graph arm, RRF fusion, rerank, token budget |
| RAG Service | `services/rag.py` | Prompt assembly, grounded answer, citation checking |
| Narrator Service | `services/narrator.py` | Documentary narrative + Devil's Advocate |
| Export Service | `services/export.py` | Obsidian vault ZIP, JSON snapshot, PDF, S3 presigned URL |

The answer is produced by whichever provider `rhm_llm_client` resolved (Anthropic, any
OpenAI-compatible endpoint, or Ollama). Nothing in `services/rag.py` is tied to a
specific vendor.

---

## 5. Neo4j Data Model

### Node Labels

Labels are enumerated in `rhm_shared_types.models.NodeLabel`; the values below are its
members, and every write path resolves labels through it.

```cypher
(:Topic       {id, name, rabbit_hole_id, created_at})
(:Source      {id, url, source_type, title, author, published_at,
               credibility_score, bias_score, retrieved_at, s3_blob_key, rabbit_hole_id})
(:Claim       {id, text, confidence, sentiment, stance,
               source_span_text, source_span_start, source_span_end, rabbit_hole_id})
(:Person      {id, name, aliases[], wikidata_id, rabbit_hole_id})
(:Organization{id, name, aliases[], rabbit_hole_id})
(:Event       {id, title, date_start, date_end, location, description, rabbit_hole_id})
```

### Relationship Types

`rhm_shared_types.models.EdgeType` is the source of truth:

```cypher
(:Source)-[:CONTAINS_CLAIM]->(:Claim)                    -- provenance invariant
(:Claim)-[:CONTRADICTS {confidence, llm_rationale}]->(:Claim)
(:Claim)-[:SUPPORTS {confidence}]->(:Claim)
(:Claim)-[:MENTIONS]->(:Person | :Organization | :Event)
(:Person)-[:AFFILIATED_WITH {role, start_date, end_date}]->(:Organization)
(:Event)-[:PRECEDES]->(:Event)
(:Event)-[:INVOLVES]->(:Person | :Organization)
(:Source)-[:CITES]->(:Source)
```

The contradiction engine also writes `(:Claim)-[:CHECKED]->(:Claim)` for pairs it
adjudicated and found not to contradict, so a re-run does not re-adjudicate them.

### Hard Invariants (enforced in the write path, not just the UI)

1. **Every `:Claim` must have at least one `CONTAINS_CLAIM` edge** before it is allowed
   to render. `GraphService.enforce_claim_provenance()` returns `False` for an orphaned
   claim so the caller can delete it, and it is called by the extraction worker. Claims
   extracted without a locatable `source_span_text` are dropped in `extraction.py`
   before writing.
2. **Every `CONTRADICTS` edge carries `confidence` and `llm_rationale`** — never bare.
3. **No string-built Cypher from user input** — all data goes through
   `neo4j_client.run_query()` parameters. Node labels and relationship types used in
   dynamic MERGE statements are validated against `NodeLabel` / `EdgeType` and
   re-emitted from the enum, never interpolated from a request body.

### Tenant scope

`rabbit_hole_id` is the tenant key. Every claim, entity, event and vector carries it,
entity and event ids are uuid5 values that include it, and every read path filters on
it. There is no Postgres row-level security; see the limitations section of `README.md`.

---

## 6. PostgreSQL Schema

Tables: `users`, `rabbit_holes`, `sources`, `jobs`, `audit_log`, `billing_usage`
(`api/app/db/models.py`).

Migrations live in `api/alembic/versions/`: `001_initial_schema`,
`002_source_uniqueness_and_indexes`, `003_tenant_scoped_sources_and_integrity` — **003
is head**. `sources` is unique on `(rabbit_hole_id, url)` and on
`(rabbit_hole_id, normalised_url)`.

---

## 7. Celery Queue Layout

Queue membership is set by `task_routes` in `workers/workers/celery_app.py`, not by
worker command lines (those only choose which queues a given worker consumes).

| Queue | Worker (compose) | Task name patterns |
|---|---|---|
| `crawl` | `worker-crawler` (`-c 4`) | `workers.tasks.expansion.*`, `workers.tasks.crawl_*`, `workers.pipeline.*`, `workers.maintenance.*` |
| `extraction` | `worker-extraction` (`-c 2`) | `workers.tasks.extraction.*`, `workers.tasks.timeline.*` |
| `contradiction` | `worker-contradiction` (`-c 2`) | `workers.tasks.contradiction.*`, `workers.tasks.credibility.*` |

**Durability:** `task_acks_late=True` + `task_reject_on_worker_lost=True`, with
`worker_prefetch_multiplier=1`. A worker crash redelivers the message rather than
dropping it; the cost is a duplicate (idempotent) crawl, not a lost one.

**No job left `running`.** Three layers: `on_task_failure` writes the terminal state
(recording a retry instead when the message was requeued), `sweep_stuck_jobs` runs on
beat every `SWEEP_INTERVAL_SECONDS` (default 900) with `FOR UPDATE SKIP LOCKED` and
skips any stage whose heartbeat is fresh, and a reconciliation pass closes holes that
are non-terminal with no non-terminal jobs.

**Time limits** are per task in `TASK_ANNOTATIONS` (e.g. article crawl soft 900 s / hard
1020 s; expansion soft 120 s / hard 180 s), with a 300 s / 360 s default for anything
without an entry.

**The DAG** is two nested chords: `expand → chord(crawl_article, crawl_reddit,
crawl_youtube, crawl_papers) → chord(extraction × N sources) → contradiction →
finalise`. Chord bodies have errbacks, and a quiet-period finaliser closes runs that
were never chord-managed.

---

## 8. Shared Packages

`rhm_shared_types`, `rhm_llm_client` and `rhm_llm_prompts` are installable Python
packages. Install all three for development:

```bash
pip install -e packages/shared-types -e packages/llm-client -e packages/llm-prompts
```

**Prompt versioning convention:**

- Constants are `SCREAMING_SNAKE_CASE_V{N}` (e.g. `CLAIM_EXTRACTION_V1`) in
  `rhm_llm_prompts/prompts.py`, re-exported from `rhm_llm_prompts.__init__.__all__`
- Import from `rhm_llm_prompts`, never inline a prompt in service code
- Roll back by bumping the import version constant
- `rhm_llm_prompts/prompts_v2.py` exists as a candidate revision but no service imports
  it yet; the seven exported `*_V1` templates are what run

---

## 9. API Contract

```
GET    /health                              → { status, service, version, environment,
                                                required[], optional[], checks{}, llm{} }
POST   /api/v1/rabbitholes                 { topic, depth, source_types[] } → 201 RabbitHoleResponse
GET    /api/v1/rabbitholes                 → [{ id, topic, status, ... }]  (max 200)
GET    /api/v1/rabbitholes/{id}            → RabbitHoleResponse
GET    /api/v1/rabbitholes/{id}/graph      → { nodes[], edges[] }   (React Flow shape)
GET    /api/v1/rabbitholes/{id}/timeline   → { events[] }
GET    /api/v1/rabbitholes/{id}/contradictions → { pairs[] }
POST   /api/v1/rabbitholes/{id}/expand     { node_id, depth } → 202 Accepted
POST   /api/v1/rabbitholes/{id}/narrative  → { text, type: "narrative" }
POST   /api/v1/rabbitholes/{id}/devils-advocate → { text, type: "devils_advocate" }
DELETE /api/v1/rabbitholes/{id}            → 204 No Content
POST   /api/v1/chat                        { rabbit_hole_id, message, history[] } → RAG answer
POST   /api/v1/export/{id}                 { format: obsidian|pdf|json } → presigned URL
GET    /api/v1/sources/{id}                → source metadata
GET    /api/v1/sources/{id}/credibility    → breakdown

WS     /ws/rabbitholes/{id}                → streams { type, rabbit_hole_id, payload }
WS     /ws/collab/{id}                     → binary frame relay between peers on the channel
```

`/health` is unauthenticated and returns 503 when a required subsystem (Postgres, Neo4j)
is down. `/docs` and `/redoc` are registered only when `DEBUG=true`.

`/ws/collab/{id}` is a relay, not a CRDT: frames are tagged with a 4-byte origin prefix,
the sender's own frames are dropped, and everything else is forwarded verbatim. Yjs (or
any other) merging happens client-side; there is no presence model and no cursor
tracking on the server.

---

## 10. LLM Model Routing

| Operation | Model role | Reason |
|---|---|---|
| Query expansion | fast | Low stakes, high volume |
| Claim extraction | fast | High volume, cheap |
| Temporal extraction | fast | Structured, low stakes |
| Contradiction adjudication | quality | High stakes — visible errors |
| Documentary narrative | quality | Quality synthesis |
| Devil's Advocate | quality | Quality synthesis |
| RAG chat answers | quality | Correctness matters more than latency here |

The concrete model is resolved at runtime from whichever provider is configured:
`LLM_MODEL_FAST` / `LLM_MODEL_QUALITY`, defaulting per provider. Anthropic, any
OpenAI-compatible endpoint, and local Ollama are all supported. **No vendor SDK is
imported anywhere** — everything speaks HTTP through `rhm_llm_client`, and the
`import-check` CI job greps for `anthropic` / `openai` / `voyageai` / `qdrant_client`
imports and fails the build if one reappears.

**Embeddings** are resolved by the same shared module in both the API and the
workers, so the read and write paths cannot disagree about the vector dimension.
An unknown model raises rather than guessing; `EMBEDDING_DIM` pins it explicitly
for self-hosted models.

**Spend ceiling:** `MAX_COST_PER_RABBIT_HOLE` (default `$2.00`, read from the
environment by `workers/workers/pipeline.py`) is compared against recorded spend before
the next stage is enqueued. It is a dispatch-time gate, not a meter over completed
calls, and it does not abort work already in flight.

---

## 11. Phase Build Roadmap

| Phase | Scope | Status |
|---|---|---|
| 1 | Core backbone: article crawler, extraction, Neo4j write, React Flow graph view | ✅ Built |
| 2 | Reddit, YouTube, papers crawlers + entity resolution | ✅ Built |
| 3 | Contradiction engine + credibility scoring | ✅ Built |
| 4 | Timeline engine + board/timeline UI | ✅ Built |
| 5 | RAG chat + Narrator + Devil's Advocate | ✅ Built |
| 6 | Obsidian/PDF export, browser extension, collaboration channel | ✅ Built (collaboration is a relay — see §9) |
| 7 | Scale, billing ledger, full observability stack | 🔲 Partial: `billing_usage` rows are written and Prometheus/Grafana ship in the prod compose; the ledger is not enforced as a spend meter and no infra exporters are deployed |

---

## 12. Definition of Done Checklist

Status reflects what the code and tests actually enforce, not what was intended.

- [x] Every visible claim traces to a specific source span. The quoted span must be
      locatable in the source text (whitespace-insensitive) or the claim is dropped,
      and character offsets are derived rather than taken from the model.
- [x] Contradiction edges always carry a rationale and a confidence score.
- [x] Citation checking: every `[claim:...]` in an answer is checked against the
      retrieved set and returned with a `verified` flag. `verified` is existence **plus**
      a significant-term overlap with the citing sentence — not entailment.
- [x] No Cypher built from unvalidated input. Labels and relationship types are
      validated against the `NodeLabel` / `EdgeType` enums before interpolation.
- [ ] CI blocks merge on lint, type check, tests, import check and Docker build. All five
      jobs exist and lint/typecheck/import/prompt/docker pass; the **test** job is red
      because nine tests in `tests/api/test_ws_auth.py` cannot mint an RSA token with the
      pinned `python-jose` (see README → *Known issues*).
- [x] The pipeline reaches a terminal state: a chord DAG marks a rabbit hole
      `completed` or `failed`, and a beat task sweeps stuck jobs.
- [x] Export to Obsidian produces a vault with claim, source, entity and contradiction
      notes that cross-link.
- [ ] Cost-per-rabbit-hole is recorded per LLM call in logs and metrics; the spend
      cap is enforced at dispatch, not against a ledger of completed calls.
- [ ] Full multiplayer CRDT: the collaboration channel is authenticated and
      origin-filtered, but merge is client-side only.

---

## 13. Local Development Setup

```bash
# 1. Clone and configure
cp .env.example .env
# Minimum required: one LLM key. Also set REDIS_PASSWORD and QDRANT_API_KEY —
# compose interpolates both with ${VAR:?} and refuses to start without them.

# 2. Start all infrastructure (from the repo root; the file lives in infra/docker/)
docker compose -f infra/docker/docker-compose.yml --env-file .env up -d \
    postgres neo4j redis qdrant minio minio-init

# 3. Python environment (all three local packages — the API imports each of them)
python3 -m venv .venv
source .venv/bin/activate
pip install -r api/requirements.txt -r workers/requirements.txt
pip install -e packages/shared-types -e packages/llm-client -e packages/llm-prompts

# 4. Initialize the Neo4j schema (once per database)
python packages/graph-schema/init_schema.py

# 5. Run Alembic migrations
cd api && alembic upgrade head && cd ..

# 6. Run tests (no infra needed)
python -m pytest tests/ eval/tests -q

# 7. Start the frontend
cd web && npm install && npm run dev

# 8. Start the API (separate terminal)
make api        # uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

The API is at http://localhost:8000 — with `DEBUG=true` the OpenAPI UI is at
http://localhost:8000/docs, and with `DEBUG=false` that route is not registered at all.
The React app runs at http://localhost:3000.

`alembic upgrade head` works both as a bare command in an activated virtualenv and as
`python -m alembic upgrade head`; the `Makefile` uses the latter so it always runs the
CLI belonging to the interpreter it was told to use.
