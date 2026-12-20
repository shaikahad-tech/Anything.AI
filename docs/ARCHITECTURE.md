# Rabbit Hole Mapper — Architecture Reference

> This file is the canonical source of truth for system design decisions, data schemas,
> API contracts, and pipeline logic. All services should be built consistent with this document.

---

## 1. Locked-In Decisions

| Decision | Choice | Rationale |
|---|---|---|
| Orchestration | **Celery + Redis** | Temporal adds ops overhead; Celery retry/backoff/chord covers all pipeline needs |
| Auth scope | **Multi-tenant SaaS** from day 1 | Multiplayer + billing require it; Clerk for JWT auth |
| Hosting | **Docker Compose (dev) → Railway/Fly.io (prod)** | Avoids k8s overhead until load demands it |
| LLM routing | **Fast model for bulk extraction, quality model for contradiction + synthesis** | Best quality/cost; provider-agnostic over plain HTTP (`rhm_llm_client`), no vendor SDK |
| Vector DB | **Qdrant** | Better production filtering than pgvector at this scale. Called over REST, not the SDK |
| Graph DB | **Neo4j 5.x + APOC + GDS** | Native graph algorithms, full-text indexes |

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
                  │ (Celery)          │  └───────┬─────────┘
                  └───┬────┬────┬────┘          │
          ┌───────────┘    │    └───────────┐    │
   ┌──────▼─────┐  ┌──────▼─────┐  ┌────────▼───┐│
   │  Crawler    │  │ Extraction │  │ Contradiction││
   │  Workers    │  │  Service   │  │   Engine     ││
   │ (per-source)│  │ (NER+LLM)  │  │ (NLI + LLM)  ││
   └──────┬─────┘  └──────┬─────┘  └────────┬─────┘│
          │               │                  │      │
          └───────┬───────┴───────┬──────────┘      │
                  │               │                 │
           ┌──────▼──────┐ ┌──────▼──────┐   ┌──────▼──────┐
           │   Neo4j     │ │   Qdrant    │   │  PostgreSQL  │
           │ (graph)     │ │ (vectors)   │   │ (app state)  │
           └─────────────┘ └─────────────┘   └─────────────┘

   Cross-cutting: Redis (cache + pub/sub) · S3/MinIO (raw blobs)
   Observability: Langfuse · Prometheus · Sentry · OpenTelemetry
```

---

## 3. Repository Layout

The layout is flat. An earlier revision of this document described an `apps/`
tree; that directory never existed, and every Docker Compose path pointed at it.

```
anything-ai/
├── api/                       # FastAPI gateway
│   ├── app/
│   │   ├── main.py            # app factory, lifespan, error handlers
│   │   ├── config.py          # Settings + production guards
│   │   ├── auth.py            # Clerk JWT (iss/azp verified)
│   │   ├── celery_client.py   # dispatch-by-name producer
│   │   ├── deps.py            # service wiring, user upsert
│   │   ├── pubsub.py          # Redis fanout for WebSockets
│   │   ├── db/                # postgres, neo4j_client, ORM models
│   │   ├── routers/           # one file per resource
│   │   ├── services/          # graph, retrieval, rag, narrator, export, ingestion
│   │   └── middleware/        # rate limiting
│   ├── alembic/               # migrations
│   ├── Dockerfile
│   └── requirements.txt
├── workers/                   # Celery workers
│   └── workers/
│       ├── celery_app.py      # queues, time limits, retry annotations, beat
│       ├── pipeline.py        # the chord DAG (entry point)
│       ├── tasks/             # one module per pipeline stage
│       └── utils/             # vector (Qdrant REST), s3, db, pubsub
├── packages/
│   ├── shared-types/          # rhm_shared_types — the API contract
│   ├── llm-client/            # rhm_llm_client — provider-agnostic chat + embeddings
│   ├── llm-prompts/           # rhm_llm_prompts — versioned templates
│   └── graph-schema/          # Cypher constraints, indexes, init script
├── web/                       # React + TypeScript frontend
├── extension/                 # Chrome MV3 browser extension
├── eval/                      # offline retrieval evaluation harness
├── tests/                     # pytest — no external services required
├── infra/                     # docker compose, prometheus, grafana
├── deploy/                    # Fly.io configs, runbook
├── docs/                      # this file, DESIGN.md
└── .github/workflows/ci.yml
```

All three Python packages under `packages/` are installable:

```bash
pip install -e packages/shared-types -e packages/llm-client -e packages/llm-prompts
```

---

## 4. Service Responsibilities

| Service | File(s) | Responsibility |
|---|---|---|
| API Gateway | `api/app/main.py` | Auth, routing, WebSocket fanout |
| Ingestion Orchestrator | `services/ingestion.py` | Topic → query expansion → Celery fan-out |
| Crawler Workers | `tasks/crawl_*.py` | One per source type, isolated failure domains |
| Extraction Service | `tasks/extraction.py` | Chunk → NER → LLM claims → Neo4j + Qdrant |
| Contradiction Engine | `tasks/contradiction.py` | Similarity cluster → LLM NLI → CONTRADICTS edges |
| Timeline Engine | `tasks/timeline.py` | Temporal extraction → Event nodes + PRECEDES edges |
| Credibility Service | `tasks/credibility.py` | Domain reputation + source type scoring |
| Graph Service | `services/graph.py` | Neo4j read/write, provenance enforcement |
| RAG Service | `services/rag.py` | Qdrant retrieval + Claude answer |
| Narrator Service | `services/narrator.py` | Documentary narrative + Devil's Advocate |
| Export Service | `services/export.py` | Obsidian vault ZIP, JSON snapshot, S3 presigned URL |

---

## 5. Neo4j Data Model

### Node Labels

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

### Hard Invariants (enforced in write path, not just UI)

1. **Every `:Claim` must have exactly one `CONTAINS_CLAIM` edge** before it is allowed
   to render. `GraphService.enforce_claim_provenance()` provides a double-check.
   Claims extracted without `source_span_text` are dropped in `extraction.py` before writing.
2. **Every `CONTRADICTS` edge must carry `confidence` and `llm_rationale`** — never bare.
3. **No string-built Cypher** — all queries go through `neo4j_client.run_query()` with
   parameters. Node labels and relationship types used in dynamic MERGE statements come from
   internal enums, never from user input.

---

## 6. PostgreSQL Schema

Tables: `users`, `rabbit_holes`, `sources`, `jobs`, `audit_log`, `billing_usage`

Migration: `api/alembic/versions/001_initial_schema.py` (+ `002` for source uniqueness)

---

## 7. Celery Queue Layout

| Queue | Workers | Tasks |
|---|---|---|
| `crawl` | `worker-crawler` (4 concurrency) | expansion, all crawl_* tasks |
| `extraction` | `worker-extraction` (2 concurrency) | extraction, timeline |
| `contradiction` | `worker-contradiction` (2 concurrency) | contradiction, credibility |

**Durability:** `task_acks_late=True` + `task_reject_on_worker_lost=True` — a worker crash
never silently drops a job. The job remains in the queue for the next worker pickup.

---

## 8. Shared Packages

Both `rhm_shared_types` and `rhm_llm_prompts` are installable Python packages.

```bash
# Install for development
pip install -e packages/shared-types
pip install -e packages/llm-prompts
```

**Prompt versioning convention:**
- Constants are `SCREAMING_SNAKE_CASE_V{N}` (e.g., `CLAIM_EXTRACTION_V1`)
- Import from `rhm_llm_prompts.prompts`, never inline in service code
- Roll back by bumping the import version constant

---

## 9. API Contract

```
POST   /api/v1/rabbitholes                 { topic, depth, source_types[] } → { id }
GET    /api/v1/rabbitholes                 → [{ id, topic, status, ... }]
GET    /api/v1/rabbitholes/{id}            → RabbitHoleResponse
GET    /api/v1/rabbitholes/{id}/graph      → { nodes[], edges[] }   (React Flow shape)
GET    /api/v1/rabbitholes/{id}/timeline   → { events[] }
GET    /api/v1/rabbitholes/{id}/contradictions → { pairs[] }
POST   /api/v1/rabbitholes/{id}/expand     { node_id, depth } → 202 Accepted
POST   /api/v1/rabbitholes/{id}/narrative  → { text, type: "narrative" }
POST   /api/v1/rabbitholes/{id}/devils-advocate → { text, type: "devils_advocate" }
DELETE /api/v1/rabbitholes/{id}            → 204 No Content
POST   /api/v1/chat                        { rabbit_hole_id, message } → RAG answer
POST   /api/v1/export/{id}                 { format: obsidian|pdf|json }
GET    /api/v1/sources/{id}/credibility    → breakdown

WS     /ws/rabbitholes/{id}                → streams { type, rabbit_hole_id, payload }
WS     /ws/collab/{id}                     → Yjs CRDT + cursor positions
```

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
imported anywhere** — everything speaks HTTP, and CI fails the build if an SDK
import reappears.

**Embeddings** are resolved by the same shared module in both the API and the
workers, so the read and write paths cannot disagree about the vector dimension.
An unknown model raises rather than guessing; `EMBEDDING_DIM` pins it explicitly
for self-hosted models.

**Token budget:** `MAX_COST_PER_RABBIT_HOLE = $2.00` (configurable in `.env`)

---

## 11. Phase Build Roadmap

| Phase | Scope | Status |
|---|---|---|
| 1 | Core backbone: article crawler, extraction, Neo4j write, Clean-mode React Flow | ✅ Built |
| 2 | Reddit, YouTube, papers crawlers + entity resolution | ✅ Built |
| 3 | Contradiction engine + credibility scoring | ✅ Built |
| 4 | Timeline engine + Board-mode UI | ✅ Built |
| 5 | RAG chat + Narrator + Devil's Advocate | ✅ Built |
| 6 | Collaboration, Obsidian/PDF export, browser extension | ✅ Built |
| 7 | Scale, billing, full observability stack | 🔲 Planned |

---

## 12. Definition of Done Checklist

Status reflects what is verified by the test suite and CI, not what was intended.

- [x] Every visible claim traces to a specific source span. The quoted span must be
      locatable in the source text (whitespace-insensitive) or the claim is dropped,
      and character offsets are derived rather than taken from the model.
- [x] Contradiction edges always carry a rationale and a confidence score.
- [x] Citation verification: every `[claim:...]` in an answer is checked against the
      retrieved set and returned with a `verified` flag.
- [x] No Cypher built from unvalidated input. Labels and relationship types are
      validated against the `NodeLabel` / `EdgeType` enums before interpolation.
- [x] CI blocks merge on lint, type check, tests, import check, and Docker build.
- [x] The pipeline reaches a terminal state: a chord DAG marks a rabbit hole
      `completed` or `failed`, and a beat task sweeps stuck jobs.
- [x] Export to Obsidian produces a vault with claim, source and entity notes that
      actually cross-link.
- [ ] Cost-per-rabbit-hole is recorded per LLM call in logs and metrics; the spend
      cap is enforced at dispatch, not against a ledger of completed calls.
- [ ] Full multiplayer CRDT: the collaboration channel is authenticated and
      origin-filtered, but Yjs merge is client-side only.

## 13. Local Development Setup

```bash
# 1. Clone and configure
cp .env.example .env
# Minimum required: ANTHROPIC_API_KEY (all others have dev defaults)

# 2. Start all infrastructure
cd infra/docker
docker compose up -d

# 3. Set up Python environment
python3 -m venv .venv
source .venv/bin/activate
pip install -e packages/shared-types -e packages/llm-prompts

# 4. Initialize Neo4j schema
python packages/graph-schema/init_schema.py

# 5. Run Alembic migrations
cd api
alembic upgrade head

# 6. Run tests (no infra needed for unit tests)
cd ../..
pytest tests/workers/ tests/api/test_graph_service.py -v

# 7. Start frontend
cd web && npm install && npm run dev

# 8. Start API (separate terminal)
cd api && uvicorn app.main:app --reload
```

The API is at http://localhost:8000/docs · React app at http://localhost:3000
