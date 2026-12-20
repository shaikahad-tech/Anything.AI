# Rabbit Hole Mapper

**Research intelligence for topics you can't trust at a glance.**

Point it at a topic. It crawls the web, Reddit, YouTube and papers; extracts atomic claims
with the exact source span that supports each one; builds a knowledge graph in Neo4j; finds
where sources *contradict* each other; and answers questions with graph-grounded RAG that
checks every citation it gives you against the retrieved evidence.

Nothing is asserted without a source you can click. Disagreement is surfaced, not averaged away.

---

## Contents

- [What it does](#what-it-does)
- [Architecture](#architecture)
- [Quickstart (Docker)](#quickstart-docker)
- [Local development without Docker](#local-development-without-docker)
- [Configuration](#configuration)
- [API surface](#api-surface)
- [How retrieval works](#how-retrieval-works)
- [Browser extension](#browser-extension)
- [Testing](#testing)
- [Troubleshooting](#troubleshooting)
- [Known issues and limitations](#known-issues-and-limitations)
- [Verification](#verification)

---

## What it does

| Stage | What happens |
|---|---|
| **1. Expand** | An LLM turns your topic into 5–10 search angles (mainstream, contrarian, historical, institutional, critical, recent) plus a seed entity list. |
| **2. Crawl** | Celery workers fetch articles (trafilatura, with a Playwright fallback for JS-heavy pages), Reddit threads, YouTube transcripts and arXiv papers. Blobs go to S3/MinIO, metadata to Postgres. |
| **3. Extract** | Each source is chunked and sent to a fast model, which returns **atomic, paraphrased claims**, each with a verbatim `source_span` and character offsets. A claim without a locatable span is dropped. |
| **4. Graph** | Claims, sources, entities and topics are written to Neo4j (`Topic` → `Source` → `Claim` → `Entity`) with constraints and full-text indexes; embeddings are upserted to Qdrant. |
| **5. Contradict** | Claim pairs about the same entity are adjudicated by a quality-tier model: contradiction, corroboration, or unrelated — with a reason and a severity. |
| **6. Answer** | Hybrid retrieval (dense + lexical, plus an optional graph arm that is **off by default**) feeds a grounded answer; every `[claim:id]` in the output is checked back against the retrieved evidence and marked `verified: true/false`. |

Extras: a timeline view, a "documentary" narrator, a Devil's Advocate brief that argues the
minority reading, source credibility scoring, and export to Obsidian / PDF / JSON.

---

## Architecture

```
                         ┌────────────────────────┐
                         │  Browser extension     │  right-click any page →
                         │  (MV3, plain JS)       │  POST /api/v1/rabbitholes
                         └───────────┬────────────┘
                                     │ Bearer <Clerk JWT>
┌──────────────┐        ┌────────────▼────────────────────────────┐
│  web/        │  HTTP  │  api/  — FastAPI gateway                │
│  React SPA   │◄──────►│  Clerk JWT auth · rate limits · /health  │
│  (Vite)      │   WS   │  REST + WebSocket progress hub           │
└──────────────┘        └───┬──────────────┬──────────────┬───────┘
                            │              │              │
              ┌─────────────▼───┐   ┌──────▼──────┐  ┌────▼─────────┐
              │  Postgres 16    │   │  Neo4j 5    │  │ Qdrant       │
              │  users, rabbit  │   │  knowledge  │  │ claims       │
              │  holes, sources │   │  graph      │  │ (vectors)    │
              │  jobs, billing  │   │  + fulltext │  └──────────────┘
              └─────────────────┘   └──────┬──────┘
                                           │
                     ┌─────────────────────┴──────────────┐
                     │  Redis: broker (db1) · results     │
                     │  (db2) · pub/sub fan-out (db0)     │
                     └─────────────────────┬──────────────┘
                                           │
        ┌──────────────────────────────────▼─────────────────────────────┐
        │  workers/ — Celery, three queues                               │
        │  crawl        extraction          contradiction                │
        │  crawl_*      extraction.*        contradiction.*              │
        │  expansion.*  timeline.*          credibility.*                │
        │  pipeline.*   (extraction_fanout) (finalize/mark_complete/…)   │
        │  maintenance.*                                                 │
        └──────────────────────────────────┬─────────────────────────────┘
                                           │  plain HTTP, no vendor SDK
                     ┌─────────────────────▼─────────────────────────────┐
                     │  packages/                                        │
                     │  rhm_llm_client   chat + embeddings, any provider │
                     │  rhm_llm_prompts  versioned prompt templates      │
                     │  rhm_shared_types Pydantic models + enums         │
                     └───────────────────────────────────────────────────┘
                     Anthropic · any OpenAI-compatible endpoint · Ollama
```

Queue membership is set by `task_routes` in `workers/workers/celery_app.py`:

| Queue | Task name prefixes |
|---|---|
| `crawl` | `workers.tasks.expansion.*`, `workers.tasks.crawl_*`, `workers.pipeline.*`, `workers.maintenance.*` |
| `extraction` | `workers.tasks.extraction.*`, `workers.tasks.timeline.*` |
| `contradiction` | `workers.tasks.contradiction.*`, `workers.tasks.credibility.*` |

Orchestration and maintenance ride on `crawl` because they only enqueue work.

**Repository layout** (flat — there is no `apps/` directory):

```
api/            FastAPI app (app/), alembic migrations, Dockerfile
workers/        Celery app, pipeline.py (the chord DAG), tasks/, utils/
packages/       three installable local packages + graph-schema (Cypher + init script)
web/            React/Vite SPA — package.json, src/, Dockerfile, nginx.conf
extension/      Manifest V3 browser extension + icon generator
infra/          docker/ (compose, dev + prod), prometheus/ (scrape + alert rules),
                grafana/ (provisioning + dashboard JSON)
deploy/         api.fly.toml, worker.fly.toml, RUNBOOK.md
scripts/        smoke.sh, backup.sh, restore.sh
eval/           offline retrieval evaluation harness, golden set, its own tests
docs/           ARCHITECTURE.md, DESIGN.md
tests/          pytest suite (no external services required)
```

The three local packages are installed editable, not from PyPI:

| Package | Import name | Purpose |
|---|---|---|
| `packages/shared-types` | `rhm_shared_types` | Pydantic request/response models, enums |
| `packages/llm-client` | `rhm_llm_client` | Provider-agnostic chat + embeddings over plain HTTP |
| `packages/llm-prompts` | `rhm_llm_prompts` | Versioned, formatted prompt templates |

---

## Quickstart (Docker)

Requires Docker with Compose v2. Nothing else.

```bash
git clone <your-fork> rabbit-hole-mapper && cd rabbit-hole-mapper
cp .env.example .env          # then set ONE provider key (see Configuration)
make up                       # or: docker compose -f infra/docker/docker-compose.yml --env-file .env up -d --build
make migrate                  # alembic upgrade head (the api container also does this on boot)
make seed-schema              # Neo4j constraints + full-text indexes (once per database)
```

`infra/docker/docker-compose.yml` interpolates two variables with `${VAR:?}`, so Compose
aborts before starting anything if they are unset or empty:

* `REDIS_PASSWORD` — Redis runs with `--requirepass`, and `REDIS_URL` /
  `CELERY_BROKER_URL` / `CELERY_RESULT_BACKEND` all embed it.
* `QDRANT_API_KEY` — Qdrant runs with `QDRANT__SERVICE__API_KEY` set.

`.env.example` ships placeholder values for both; replace them
(`openssl rand -hex 24`) rather than shipping the placeholders.

Then check it came up honestly:

```bash
curl -s localhost:8000/health | python -m json.tool
```

The response is derived from live probes, not hardcoded (`api/app/main.py`, `health()`):

```json
{
  "status": "ok",
  "service": "rhm-api",
  "version": "0.2.0",
  "environment": "development",
  "required": ["postgres", "neo4j"],
  "optional": ["redis", "qdrant", "llm"],
  "checks": {
    "postgres": {"ok": true, "required": true, "error": null, "detail": null},
    "neo4j":    {"ok": true, "required": true, "error": null, "detail": null},
    "redis":    {"ok": true, "required": false, "error": null, "detail": null},
    "qdrant":   {"ok": true, "required": false, "error": null, "detail": null},
    "llm":      {"ok": true, "required": false, "error": null,
                 "detail": {"chat_provider": "openai", "embedding_dim": 1536}}
  },
  "llm": {"chat_provider": "openai", "embedding_dim": 1536}
}
```

`status` is `ok` when every probe answers, `degraded` (HTTP 200) when a *required* subsystem
is up and an optional one is not, and `error` (HTTP 503) when Postgres or Neo4j is down. There
is deliberately no `auth` field: `/health` is unauthenticated and does not tell an anonymous
caller which authentication mode is active.

Services and ports. Datastores are published on `127.0.0.1` only; the API and the web
container are published on all interfaces (`8000:8000`, `3000:80`) because they are the two
things you point a browser at:

| Service | URL | Credentials |
|---|---|---|
| API | http://localhost:8000 · docs at `/docs` | dev bypass, no token needed |
| Web | http://localhost:3000 | see note in *Known issues* |
| Neo4j browser | http://localhost:7474 | `neo4j` / `rabbitholepass` |
| MinIO console | http://localhost:9001 | `minioadmin` / `minioadmin` |
| Postgres | `localhost:5432` | `rhm` / `rhm`, db `rabbithole` |
| Redis | `localhost:6379` | requires `REDIS_PASSWORD` (`--requirepass`) |
| Qdrant | http://localhost:6333 | requires `QDRANT_API_KEY` |

Create your first rabbit hole:

```bash
curl -s -X POST localhost:8000/api/v1/rabbitholes \
  -H 'Content-Type: application/json' \
  -d '{"topic": "the 1970s copper futures squeeze", "depth": 2, "source_types": ["article", "paper"]}'
```

`depth` is 1–3 (`RabbitHoleCreate` enforces `ge=1, le=3`), `source_types` is a non-empty
subset of `article`, `reddit`, `youtube`, `paper`. Progress streams over
`ws://localhost:8000/ws/rabbitholes/{id}`.

---

## Local development without Docker

You still need Postgres, Neo4j, Redis, Qdrant and MinIO. The cheap way is to run only the
datastores in Docker and everything else on the host:

```bash
docker compose -f infra/docker/docker-compose.yml --env-file .env up -d \
    postgres neo4j redis qdrant minio minio-init

python3.12 -m venv .venv && source .venv/bin/activate
make install PYTHON=python            # api + worker deps, editable packages, ruff/mypy/pytest
make migrate                          # Postgres schema
make seed-schema                      # Neo4j schema
make api                              # uvicorn --reload on :8000
```

Workers, in a second terminal:

```bash
export PYTHONPATH=workers:packages/shared-types:packages/llm-client:packages/llm-prompts
celery -A workers.celery_app worker -Q crawl -c 4 --loglevel=info
celery -A workers.celery_app worker -Q extraction -c 2 --loglevel=info
celery -A workers.celery_app worker -Q contradiction -c 2 --loglevel=info
```

The stuck-job sweeper is a Celery **beat** entry (`beat_schedule` in `celery_app.py`), so
without a fourth process nothing reaps jobs left `running` by a dead worker:

```bash
celery -A workers.celery_app beat --loglevel=info
```

The web app:

```bash
cd web && npm install && npm run build    # tsc -b && vite build
make web                                  # vite dev server on :3000
```

Useful targets: `make test`, `make lint`, `make fmt`, `make typecheck`, `make logs SERVICE=api`,
`make clean`. `make help` lists them all.

---

## Configuration

Everything the API reads goes through `api/app/config.py` (pydantic-settings, `case_sensitive`,
unknown keys ignored). Only an LLM key is strictly required; an **embedding** configuration is
required for ingestion. A handful of worker and pipeline knobs are read straight from
`os.environ` and are listed separately below.

### LLM providers — pick one, all plain HTTP

| Variable | Default | Notes |
|---|---|---|
| `LLM_PROVIDER` | auto-detected | `anthropic`, `openai` (any OpenAI-compatible endpoint) or `ollama` |
| `ANTHROPIC_API_KEY` | — | Anthropic Messages API |
| `OPENAI_API_KEY` | — | Any key works: OpenAI, Groq, Together, OpenRouter, vLLM, LM Studio, Gemini's compat endpoint |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | Point this at any compatible endpoint |
| `OLLAMA_BASE_URL` | — | e.g. `http://localhost:11434` — fully local, no paid key |
| `LLM_MODEL` | provider default | Default model for both tiers |
| `LLM_MODEL_FAST` | provider default | Bulk extraction tier |
| `LLM_MODEL_QUALITY` | provider default | Contradiction adjudication + synthesis tier |

### Embeddings — required for ingestion

| Variable | Default | Notes |
|---|---|---|
| `EMBEDDING_PROVIDER` | — | `openai`, `voyage` or `ollama` |
| `EMBEDDING_MODEL` | — | e.g. `text-embedding-3-small`, `voyage-3`, `nomic-embed-text` |
| `EMBEDDING_DIM` | resolved from the model name | **Set this** for a self-hosted model that isn't in the built-in table |

The vector dimension is resolved from the model name at startup and the Qdrant collection is
created (or verified) at exactly that size. See *Troubleshooting* for the mismatch case.

### Datastores

| Variable | Default (matches compose) |
|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://rhm:rhm@localhost:5432/rabbithole` |
| `SYNC_DATABASE_URL` | `postgresql://rhm:rhm@localhost:5432/rabbithole` (workers, alembic) |
| `NEO4J_URI` / `NEO4J_USER` / `NEO4J_PASSWORD` | `bolt://localhost:7687` / `neo4j` / `rabbitholepass` |
| `REDIS_URL` | `redis://localhost:6379/0` (compose: `redis://:<REDIS_PASSWORD>@redis:6379/0`) |
| `CELERY_BROKER_URL` / `CELERY_RESULT_BACKEND` | `redis://localhost:6379/1` / `…/2` |
| `QDRANT_URL` / `QDRANT_API_KEY` / `QDRANT_COLLECTION` | `http://localhost:6333` / empty / `claims` |
| `S3_ENDPOINT` / `S3_ACCESS_KEY` / `S3_SECRET_KEY` / `S3_BUCKET` / `S3_REGION` | `http://localhost:9000` / `minioadmin` / `minioadmin` / `rabbithole-blobs` / `us-east-1` |

### Auth, limits, observability

| Variable | Default | Notes |
|---|---|---|
| `ENVIRONMENT` | `development` | `development` \| `test` \| `production` |
| `DEBUG` | `false` (`.env.example`: `true`) | Enables `/docs`, `/redoc` and the dev auth bypass |
| `SECRET_KEY` | dev default | Must be changed in production |
| `CORS_ORIGINS` | `["http://localhost:3000"]` | JSON list; doubles as the `azp` allowlist |
| `CLERK_SECRET_KEY` | empty | **Empty + `DEBUG=true` + `ENVIRONMENT=development` ⇒ dev auth bypass** |
| `CLERK_PUBLISHABLE_KEY` | empty | Read by the frontend only; unused by the API |
| `CLERK_ISSUER` | empty | Required in production; the JWT `iss` claim is verified |
| `CLERK_AUDIENCE` | empty | Verified when set |
| `CLERK_JWKS_URL` | derived from the issuer | Override only if you host JWKS elsewhere |
| `REQUIRE_TOKEN_AZP` | `true` | Requires `azp` ∈ `CORS_ORIGINS`; must stay `true` in production |
| `JWKS_CACHE_TTL_SECONDS` | `3600` | Cache TTL; refreshed early on an unknown `kid` |
| `JWKS_MIN_REFRESH_SECONDS` / `JWKS_REJECTED_KID_TTL_SECONDS` / `JWKS_REJECTED_KID_MAX` | `30` / `300` / `256` | Negative-cache bounds for unknown `kid`s |
| `RATE_LIMIT_ENABLED` | `true` | Redis-backed sliding window |
| `RATE_LIMIT_CREATE_PER_HOUR` | `10` | Per user, rabbit-hole creation and expand |
| `RATE_LIMIT_LLM_PER_HOUR` | `50` | Per user, chat / narrative / devils-advocate / export |
| `MAX_COST_PER_RABBIT_HOLE` | `2.0` | USD ceiling checked before the next stage is enqueued |
| `RAG_CONTEXT_BUDGET_TOKENS` | `6000` | Evidence budget handed to the answerer |
| `RAG_TOP_K` | `12` | **Read by nothing** — retrieval's window is the budget above |
| `RAG_DENSE_SCORE_FLOOR` | `0.25` | **Read by nothing** — the live floor is `DENSE_SCORE_FLOOR = 0.25` in `services/retrieval.py` |
| `LANGFUSE_SECRET_KEY` / `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_HOST` | empty | Declared in `Settings`, **read by nothing** — there is no Langfuse exporter |
| `SENTRY_DSN` / `OTEL_EXPORTER_OTLP_ENDPOINT` | empty | Optional; unset = disabled |
| `SERPER_API_KEY` | empty | Optional; article search falls back to DuckDuckGo |
| `REDDIT_CLIENT_ID` / `REDDIT_CLIENT_SECRET` / `REDDIT_USER_AGENT` | empty / empty / `RabbitHoleMapper/1.0` | Needed for Reddit crawling |
| `YOUTUBE_API_KEY` | empty | Needed for YouTube crawling; without it the YouTube crawler skips and records the reason |
| `SEMANTIC_SCHOLAR_API_KEY` | empty | Optional paper-search key |

### Worker and pipeline knobs (read from `os.environ`, not from `Settings`)

| Variable | Default | Effect |
|---|---|---|
| `RHM_GRAPH_ARM` | `0` | `1` enables the graph-expansion arm in retrieval (off by default — see *How retrieval works*) |
| `SWEEP_INTERVAL_SECONDS` | `900` | Beat interval for `sweep_stuck_jobs` |
| `STAGE_HEARTBEAT_TTL_SECONDS` | `300` | A stage whose heartbeat is fresher than this is not declared stuck |
| `STUCK_JOB_SECONDS` | `0` | Extra grace on top of the heartbeat before a job counts as stuck |
| `RUN_STATE_TTL_SECONDS` | `86400` | TTL of the per-run pipeline state key |
| `PIPELINE_QUIET_PERIOD_SECONDS` / `PIPELINE_MAX_QUIET_DEFERRALS` | `120` / `20` | Quiet-period finaliser for non-chord runs |
| `CRAWL_BUDGET_BASE` / `CRAWL_BUDGET_PER_DEPTH` / `CRAWL_BUDGET_HARD_CAP` | `4` / `2` / `32` | How many sources a crawl may produce |
| `CONTRADICTION_SIMILARITY_THRESHOLD` / `CONTRADICTION_MAX_SEEDS` / `CONTRADICTION_NEIGHBOURS_PER_SEED` / `CONTRADICTION_MAX_PAIRS` | `0.62` / `200` / `6` / `120` | Contradiction candidate generation |
| `CONTRADICTION_PROMPT_VERSION` | `v1` | Which adjudication prompt version to use |
| `BROKER_SOCKET_TIMEOUT` / `BROKER_SOCKET_CONNECT_TIMEOUT` | `10` / `10` | Bound every broker socket operation |

`Settings` refuses to construct when `ENVIRONMENT=production` and any of these hold, so the
process fails at boot rather than serving insecurely (`_production_guards`):

1. `DEBUG=true`
2. `SECRET_KEY` still starts with `dev-secret-key`
3. `CLERK_SECRET_KEY` empty
4. `CLERK_ISSUER` empty
5. `CORS_ORIGINS` contains `*`
6. `CORS_ORIGINS` has no non-blank origin
7. `REQUIRE_TOKEN_AZP=false`
8. `NEO4J_PASSWORD` is still `rabbitholepass`
9. `S3_SECRET_KEY` is still `minioadmin`

---

## API surface

All routes below are prefixed `/api/v1` unless marked otherwise. Every route requires a Clerk
bearer token **except** `/health`, the two WebSockets' handshake is authenticated in-band, and
development with the auth bypass on accepts everything. Ownership is enforced per rabbit hole:
a UUID you don't own is a 404, not a 403.

| Method | Path | Status | Purpose |
|---|---|---|---|
| `GET` | `/health` | 200 / 503 | Per-subsystem reachability + resolved LLM/embedding provider |
| `POST` | `/rabbitholes` | 201 | Create a rabbit hole and enqueue ingestion |
| `GET` | `/rabbitholes` | 200 | List yours (newest first, max 200) |
| `GET` | `/rabbitholes/{id}` | 200 | Status, topic, depth, source types |
| `GET` | `/rabbitholes/{id}/graph` | 200 | React-Flow-ready nodes and edges |
| `GET` | `/rabbitholes/{id}/timeline` | 200 | Dated events derived from claims |
| `GET` | `/rabbitholes/{id}/contradictions` | 200 | Adjudicated contradicting claim pairs |
| `POST` | `/rabbitholes/{id}/expand` | 202 | Expand one node further (`node_id`, `depth`) |
| `DELETE` | `/rabbitholes/{id}` | 204 | Delete the row, its graph, its vectors and its blobs |
| `POST` | `/rabbitholes/{id}/narrative` | 200 | Documentary-style walkthrough |
| `POST` | `/rabbitholes/{id}/devils-advocate` | 200 | Brief arguing the minority reading |
| `POST` | `/chat` | 200 | Graph-grounded RAG answer + checked citations |
| `POST` | `/export/{id}` | 200 | `json` \| `obsidian` \| `pdf` (presigned S3 URL) |
| `GET` | `/sources/{id}` | 200 | Source metadata and fetch status |
| `GET` | `/sources/{id}/credibility` | 200 | Credibility breakdown for a source |
| `WS` | `/ws/rabbitholes/{id}` | — | Live ingestion progress |
| `WS` | `/ws/collab/{id}` | — | Binary frame relay for collaboration (see *Known issues*) |
| `GET` | `/docs`, `/redoc` | — | OpenAPI UI — **only when `DEBUG=true`** |

Chat request/response (`ChatRequest` / `ChatResponse` in `rhm_shared_types.models`):

```bash
curl -s -X POST localhost:8000/api/v1/chat -H 'Content-Type: application/json' -d '{
  "rabbit_hole_id": "…", "message": "Who disputes the official account?", "history": []
}'
```

```json
{
  "answer": "Two sources dispute it [claim:9f1c…], while three corroborate the timeline [claim:44ab…].",
  "sources": [ … ],
  "claim_ids": ["9f1c…", "44ab…"],
  "conversation_id": "…",
  "citations": [{ "claim_id": "9f1c…", "verified": true, "source_url": "https://…" }]
}
```

`citations[].verified` is `resolved AND supports_claim` (`RAGService.citation_verdicts`):

* **resolved** — the cited id was in the retrieved evidence. An id the model invented is
  returned with `verified: false` and is *not* echoed in `claim_ids`.
* **supports_claim** — the claim shares at least one significant term with the sentence the
  marker sits in (unless it is the top-ranked claim, or the sentence has no significant terms).

That is an existence-plus-overlap check, **not** entailment: it cannot tell you the claim
actually supports the sentence, only that it is on-topic and real. The answer text is never
rewritten; the flags are there so the UI can mark what it got.

---

## How retrieval works

`api/app/services/retrieval.py` — two arms always on, a third off by default, fused,
reranked, budgeted:

```
 question ──┬─► dense   (Qdrant, cosine, limit 30, floor 0.25)  ─┐
            ├─► lexical (Neo4j full-text, limit 30)              ─┼─► RRF (k=60) ─► graph 1-hop*
            └─► graph*  (top 6 seeds × 4 neighbours each)         ─┘      │        (* off by default)
                                                                        ▼
                                              deterministic rerank ─► token budget ─► prompt
```

1. **Dense** — Qdrant is called over its **REST API** via `httpx`, not the SDK (the SDK's
   `search` was replaced by `query_points` in 1.10+, which is exactly the drift that broke this
   repo once). Hits below `DENSE_SCORE_FLOOR` (0.25) are dropped before fusion.
2. **Lexical** — a Neo4j full-text query over claim text, so exact names, numbers and rare terms
   still surface when the embedding is fuzzy. The tenant filter is applied *before* the
   `LIMIT`, not after.
3. **Graph expansion** — `GRAPH_ARM_ENABLED` is `os.environ.get("RHM_GRAPH_ARM", "0") == "1"`,
   so **the arm is off unless you set `RHM_GRAPH_ARM=1`**. When on, the top 6 seeds are expanded
   one hop in Neo4j (`GRAPH_EXPANSION_PER_SEED = 4`).
4. **RRF fusion** (`RRF_K = 60`) — rank-based, because cosine scores and BM25 scores are not
   comparable; normalising them is how you get silent quality regressions.
5. **Rerank** — cheap, deterministic, and *additive* in fused-score units:
   `fused_score += RERANK_WEIGHT * step * bonus` with `RERANK_WEIGHT = 0.35`. It is a
   tie-breaker inside one rank band, not a reordering of the head of the list. Deterministic on
   purpose: it's testable.
6. **Budget** — results are trimmed to `RAG_CONTEXT_BUDGET_TOKENS`, keeping the best.
7. **Citation check** — the model must cite `[claim:<id>]`. Each marker is matched against the
   retrieved set and, where the claim resolved, against the sentence it sits in (see the API
   section). The response carries the resolved claim IDs and the sources they came from.

Every retrieved claim carries which arm found it and its fused score, so a bad answer can be
traced to the arm that produced it. The whole pipeline is behind `VectorStore` / `GraphStore`
protocols, which is why the test suite runs with no Qdrant and no Neo4j.

---

## Browser extension

`extension/` is a Manifest V3 extension (version 0.2.0, Chrome 116+) that seeds a rabbit hole
from any page, Reddit thread or YouTube video.

```bash
# chrome://extensions → Developer mode → Load unpacked → select extension/
```

Configuration lives in `chrome.storage.local` — no rebuild needed:

| Key | Default | Meaning |
|---|---|---|
| `rhm_token` | empty | Clerk JWT; sent as `Authorization: Bearer <token>` when present |
| `rhm_api_base` | `http://localhost:8000/api/v1` | API base |
| `rhm_app_base` | `http://localhost:3000` | Web app base, for opening the created rabbit hole |

Set them from the extension's service-worker console (`chrome://extensions` → *service worker*):

```js
chrome.storage.local.set({
  rhm_token: 'eyJhbGciOi…',                       // omit against a local API with the dev bypass
  rhm_api_base: 'https://api.rabbitholemapper.app/api/v1',
  rhm_app_base: 'https://rabbitholemapper.app',
});
```

`host_permissions` is limited to `http://localhost:8000/*` and
`https://*.rabbitholemapper.app/*`; if you self-host elsewhere, add your origin to
`extension/manifest.json`. A 401 is reported in the popup with the reason, and the background
worker sets a `!` badge instead of failing silently.

Icons (`extension/icons/icon{16,48,128}.png`) are generated, not committed binaries from
elsewhere: `python extension/tools_gen_icons.py` writes them with `zlib` + `struct` only — no image
library, no download.

---

## Testing

```bash
make test                              # python -m pytest tests/ eval/tests -q
python -m pytest tests/ eval/tests -q  # the same thing, spelled out
python -m pytest tests/ -q             # only the application suite
```

`make test` collects **both** suites — `TEST_PATHS := tests/ eval/tests` in the `Makefile`, and
`testpaths` in `pytest.ini` lists the same two directories.

The suite needs **no external services** — Qdrant and Neo4j are in-memory fakes behind the
`VectorStore` / `GraphStore` protocols, and `tests/conftest.py` pins a deterministic embedding
configuration. `pytest.ini` puts `api/`, `workers/` and the three packages on `sys.path`, so no
install step is required for the tests themselves.

What CI runs on every push and pull request to `main` (`.github/workflows/ci.yml`):

| Job | Command |
|---|---|
| `lint` | `pip install ruff==0.17.8`; `ruff check api workers packages tests eval` + `ruff format --check api workers packages tests` |
| `typecheck` | `mypy packages/ api/app --ignore-missing-imports` (mypy 2.5.0) |
| `test` | `python -m pytest tests/ eval/tests -q`, then `cd eval && python run_eval.py --strict` |
| `import-check` | builds the OpenAPI spec (`≥ 10` paths), loads `workers.celery_app` and asserts five named tasks are registered, and greps for direct `anthropic`/`openai`/`voyageai`/`qdrant_client` imports |
| `prompt-check` | imports `rhm_llm_prompts` and formats every template with a full placeholder map |
| `docker` | builds `api/Dockerfile` and `workers/Dockerfile` with the repo root as context (**not** `web/`) |

The `import-check` job is the one that would have caught the missing `qdrant-client` /
`anthropic` imports: it fails on a module that can't be resolved, before any request is served.
Its SDK grep is what keeps the provider-agnostic promise honest.

The test job installs `api/requirements.txt` plus `pytest`, `pytest-asyncio`, `pytest-env` and
`tenacity` — not `workers/requirements.txt`. Worker code is imported only by the
`import-check` job, which installs both.

---

## Troubleshooting

### "No language model is configured" / endpoints return 503

`GET /health` shows `checks.llm.detail.chat_provider: "unconfigured: …"` with the reason (and
the same object under the top-level `llm` key). The API starts fine without an LLM (crawling
and graph reads still work); only LLM-backed routes fail, with a 503 whose detail names the
problem.

- No key at all → set one of `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or `OLLAMA_BASE_URL`.
- Key set but the provider wasn't picked → set `LLM_PROVIDER` explicitly (`openai` also covers
  Groq, Together, OpenRouter, vLLM, LM Studio and Gemini's compat endpoint via `OPENAI_BASE_URL`).
- Ollama → it must be reachable from *inside* the container: `http://host.docker.internal:11434`
  on Docker Desktop, or the service name on a compose network. `localhost` means the container.

### Embedding dimension mismatch

Symptoms: ingestion fails on every upsert; `/health` shows an `embedding_dim` that doesn't match
the live collection; Qdrant logs 400s on `/points`.

The dimension is resolved from the model name and asserted at startup. Two fixes:

```bash
# 1. Tell the client the real size (required for self-hosted models not in its table)
echo 'EMBEDDING_DIM=1024' >> .env

# 2. Re-create the collection at the new size — Qdrant cannot resize in place.
#    The container runs with QDRANT__SERVICE__API_KEY set, so the REST call needs
#    the same key the API uses (a bare curl gets 401).
set -a; . ./.env; set +a
curl -sS -X DELETE http://localhost:6333/collections/claims \
  -H "api-key: $QDRANT_API_KEY"
# then restart the API; it recreates the collection at the configured dimension
```

Changing the embedding *model* always means re-ingesting: old vectors and new vectors are not
comparable even at the same dimension.

### Qdrant collection has the wrong size / "collection already exists"

The API verifies the live collection against the configured dimension at startup and logs
`api.startup.qdrant_ready` with the size, or an error naming the mismatch. If you changed
`EMBEDDING_MODEL` without dropping the collection, that's the mismatch. Delete and recreate as
above, then re-run ingestion for the affected rabbit holes.

### Neo4j unreachable

Startup logs `api.startup.neo4j_unreachable` and keeps serving — Postgres-backed routes still
answer and graph routes fail per request. `/health` is a different matter: Neo4j is a *required*
subsystem, so the payload carries `checks.neo4j.ok: false` and the response status is `error`
with HTTP 503.

- Container not up yet: `docker compose -f infra/docker/docker-compose.yml ps neo4j`.
- Wrong credentials: `NEO4J_AUTH` in compose and `NEO4J_PASSWORD` in `.env` must agree.
- Schema never seeded: graph writes work but full-text search and constraints don't — run
  `make seed-schema`.
- From the host, the bolt URI is `bolt://localhost:7687`; from another container it is
  `bolt://neo4j:7687`.

### Dev auth bypass — and how to prove it's off

With `ENVIRONMENT=development`, `DEBUG=true` and `CLERK_SECRET_KEY` empty, every request runs as
the synthetic dev user (`dev@localhost`); no token is required. `Settings.dev_auth_bypass`
encodes exactly that conjunction, and the production guard refuses to construct with a dev
secret key, a missing issuer or `DEBUG=true`, so the bypass cannot leak into production.
`/health` no longer reports the auth mode at all (it is unauthenticated); to check the bypass is
off, call a protected route without a token and expect 401:

```bash
curl -s -o /dev/null -w '%{http_code}\n' localhost:8000/api/v1/rabbitholes
```

To test real auth locally, set `CLERK_SECRET_KEY`, `CLERK_ISSUER` (and `CLERK_AUDIENCE` if your
Clerk app has one), keep `DEBUG=true`, and pass a real token:

```bash
curl -H "Authorization: Bearer $CLERK_JWT" localhost:8000/api/v1/rabbitholes
```

A token minted for a different Clerk application is rejected — `iss` is verified, `azp` must be
in `CORS_ORIGINS` (`REQUIRE_TOKEN_AZP`), and JWKS is cached with a TTL and refreshed on an
unknown `kid`.

### "Could not enqueue the ingestion job" (503)

The broker is down. `docker compose … ps redis`, `make logs SERVICE=worker-crawler`. The rabbit
hole row is committed *before* dispatch, so a broker outage leaves a `failed` record rather than
losing your request.

---

## Known issues and limitations

Verified against this snapshot by running the thing being described. Where a claim below is a
limitation of *this repository*, the command that demonstrates it is given.

- **`tests/api/test_ws_auth.py` cannot pass with the pinned `python-jose`.** Nine of its tests
  mint tokens with `jose.jwt.encode(claims, rsa_private_key_object, …)`; `python-jose` 3.4.0's
  `CryptographyRSAKey` only accepts a public key, a JWK dict or PEM bytes, so every one of them
  errors with `JWSError: Unable to parse an RSA_JWK from key: <…RSAPrivateKey…>` before the code
  under test runs. Reproduced with `python-jose` 3.2.0, 3.3.0 and 3.4.0 (the pinned version), on
  `cryptography` 41 and 51. Fix is in the test file (serialise the key to PEM or build a JWK),
  not in the docs; until then `pytest` is red and the WebSocket auth path is effectively
  untested.
- **Two documented RAG settings are dead.** `RAG_TOP_K` and `RAG_DENSE_SCORE_FLOOR` exist in
  `api/app/config.py` and in `.env.example`, but nothing reads them: the retrieval window is
  `RAG_CONTEXT_BUDGET_TOKENS` and the dense floor is the module constant
  `DENSE_SCORE_FLOOR = 0.25` in `services/retrieval.py`. Setting them changes nothing.
- **`LANGFUSE_*` is declared but unused.** `Settings` has the three fields; no code reads them
  and no exporter is installed. Observability today is Prometheus + Sentry + OpenTelemetry.
- **`scripts/smoke.sh` reads fields `/health` no longer returns.** It parses a top-level
  `"neo4j"` boolean and an `"auth"` string; the API returns `checks.neo4j.ok` and deliberately
  publishes no auth mode. So check 2 always fails with "health payload has no boolean 'neo4j'
  field", and the `dev-bypass` warning can never fire. The script needs updating, not the API.
- **The `web` compose service passes `VITE_API_BASE` at runtime.** Vite inlines
  `import.meta.env.VITE_API_BASE` at **build** time, and `web/Dockerfile` declares it as
  `ARG VITE_API_BASE=http://localhost:8000`. `infra/docker/docker-compose.yml` sets it under
  `environment:` and not under `build.args:`, so the containerised SPA always talks to
  `http://localhost:8000` regardless of what `.env` says. Pass it as a build arg.
- **The browser extension's `seed_url` is silently dropped.** `RabbitHoleCreate` accepts only
  `topic`, `depth` and `source_types`; `extension/background.js` sends `seed_url` and Pydantic
  ignores unknown keys by default, so crawling starts from the topic, not the page you
  right-clicked.
- **Collaboration is a channel, not a feature.** `/ws/collab/{id}` relays opaque binary frames
  to the other peers on the channel (its own frames are filtered out by a 4-byte origin
  prefix). It carries CRDT updates but performs no merge: there is no server-side CRDT, no
  presence model, no cursor tracking and no conflict resolution.
- **Cost control is a ceiling, not a meter.** `MAX_COST_PER_RABBIT_HOLE` is compared against
  recorded spend before the next stage is enqueued (`pipeline.py`); it does not abort a crawl
  already in flight, and it is read from the environment by the workers, so the API's
  `Settings` copy is not what enforces it.
- **Tenant isolation is enforced in the write keys and at the API boundary — not by the
  database.** Every Neo4j `MERGE` key, entity/event id and Qdrant payload carries
  `rabbit_hole_id`, `sources` is unique on `(rabbit_hole_id, url)` and `(rabbit_hole_id,
  normalised_url)`, and every API read goes through `get_owned_rabbit_hole` (404 for a hole you
  don't own). There is no Postgres row-level security, and a worker trusts the `rabbit_hole_id`
  in the task payload — the ownership check happens once, in the API, before dispatch.
- **Crawler coverage depends on optional keys.** Without `SERPER_API_KEY`, article search falls
  back to scraping DuckDuckGo's HTML endpoint (thinner, more fragile results); without
  `REDDIT_CLIENT_ID`/`REDDIT_CLIENT_SECRET`, `reddit` sources are skipped; without
  `YOUTUBE_API_KEY`, `youtube` sources are skipped and the skip is recorded on the job.
- **`mypy` runs with `--ignore-missing-imports` only.** There is no `py.typed` in the local
  packages and no stubs for `boto3`/`reportlab`/`jose`, so that flag is load-bearing. The
  `Makefile` target and CI run the identical command (`mypy packages/ api/app
  --ignore-missing-imports`); the workers are excluded from type checking entirely.
- **`api/pyproject.toml` is a build-metadata stub, not a dependency list.** It declares
  `dependencies = []` and says so in a comment; `api/requirements.txt` is the single source of
  truth. `workers/requirements.txt` *does* pin `pydantic` (and explains why: the image installs
  the local packages with `--no-deps`).

---

## Verification

What is actually checked, and — more usefully — what is not. Numbers below are from the commands
shown, run in this checkout on 2026-12-20.

### The test suite

```bash
$ python -m pytest tests/ eval/tests -q
...
9 failed, 434 passed in 3.40s

$ python -m pytest tests/ eval/tests -q --cov=api --cov-report=term
TOTAL                               2176    862    60%
```

443 tests are collected: 371 in `tests/`, 72 in `eval/tests/`. **434 pass and 9 fail** — every
failure is in `tests/api/test_ws_auth.py`, for the `python-jose` reason described under *Known
issues*. `eval/tests` is green on its own (`72 passed`), as is `tests/` with the WebSocket-auth
module deselected (`357 passed, 14 deselected`). There are no `xfail` markers anywhere in the
tree; the no-expiry token case is a plain test that expects a rejection.

- **No network, no database, no API keys.** Every store is an in-memory fake behind the
  `VectorStore` / `GraphStore` protocols; auth tests mint JWTs locally against a throwaway RSA
  key and stub the JWKS cache; route tests drive the real ASGI app through `httpx.ASGITransport`
  with `dependency_overrides`. Redis-backed rate limiting is disabled in the route tests.
- **Coverage of `api/`: 60%** (2176 statements, 862 missed). The thin spots are the ones that
  need a live service or a browser: `routers/ws.py` 20%, `services/export.py` 20%,
  `services/narrator.py` 30%, `telemetry.py` 32%, `pubsub.py` 38%, `auth.py` 43%. The
  well-covered ones are `db/postgres.py` and `middleware/rate_limit.py` at 100%,
  `config.py` 98%, `db/models.py` 97%, `services/rag.py` 97%, `deps.py` 83%. `workers/` and the
  Alembic migrations are not covered by this suite at all.
- **Lint and types are clean at their pins:** `ruff check api workers packages tests eval` →
  `All checks passed!`, `ruff format --check` → `82 files already formatted`, and
  `mypy packages/ api/app --ignore-missing-imports` → `Success: no issues found in 36 source
  files`, all at `ruff==0.17.8` / `mypy==2.5.0` — the same pins CI installs.

### The retrieval evaluation

```bash
python eval/run_eval.py                          # full hybrid + gate
python eval/run_eval.py --baseline term-overlap  # the negative control
python eval/run_eval.py --all                    # ablations + control side by side
```

Run it from the repository root. `cd eval && python run_eval.py` also works; `cd eval && python
eval/run_eval.py` does not (there is no `eval/` inside `eval/`).

Live output of the shipped configuration:

```
metric                 full-hybrid   floor
recall@1                    0.8056   >= 0.70
recall@3                    0.9722   >= 0.85
recall@5                    0.9861   >= 0.90
recall@10                   1.0000   >= 0.95
MRR                         0.9213   >= 0.80
nDCG@10                     0.9344   >= 0.80
citation precision          0.6346   >= 0.45
citation recall             0.8654   >= 0.65
groundedness                0.8590   >= 0.80
refusal accuracy            0.0000   (not gated)
false refusal rate          0.2778   (not gated)
gate [full-hybrid]: PASS
```

**What it does prove.** On a 65-claim, 3-topic, 42-question golden set (36 answerable, 22 of the
42 phrased without their target's distinctive vocabulary), the shipped pipeline clears floors of
recall@1 0.70, recall@5 0.90, MRR 0.80 and nDCG@10 0.80, while the trivial term-overlap sort
scores 0.4861 / 0.7361 / 0.6321 / 0.6816 and fails them. `--baseline term-overlap` asserts that
gap on every run: if the trivial ranker ever clears a ranking floor, the evaluation exits
non-zero and says the golden set is too easy. That is the property the previous evaluation
lacked — it was measured by a benchmark that a bag of words could pass.

**What it does not prove.**

- The **dense arm is an LSA surrogate**, not a trained encoder (see `eval/harness.py`). It is fit
  on the 65 golden claims, so it knows nothing beyond their co-occurrence statistics. The margin
  over the term-overlap control is real *for this surrogate*; it says nothing about the quality of
  the production embedding model, and no number in `eval/results.json` should be quoted as an
  embedding-quality claim.
- The **corpus is small and synthetic-realistic**, and the floors are calibrated against it. They
  are regression guards, not quality targets: a floor of 0.70 recall@1 means "this set has not
  regressed", not "70% of real queries are answered".
- **Refusal accuracy and false-refusal rate are reported but not gated.** Refusal here is produced
  by a deterministic stub, and deciding whether a corpus can answer a question is an entailment
  judgement the stub can only approximate; on paraphrased questions it cannot separate "the corpus
  is silent about duck eggs" from "the question did not reuse the claim's words". Gating those two
  numbers would gate the stub's heuristic.
- **Citations are checked for existence plus sentence overlap, not support.** `RAGService` verifies
  that a cited claim id was retrieved and that it shares a significant term with its sentence. It
  does not verify entailment. Citation precision here therefore measures "did the answer cite
  something acceptable", not grounded entailment.
- **The graph arm contributes nothing measurable on this set — and neither does the rerank, as
  currently measured.** With the arm off by default, `--all` prints `no-graph` identical to
  full-hybrid on every metric, and `no-rerank` identical as well; only `no-lexical` moves
  (recall@1 0.8056 → 0.7361, MRR 0.9213 → 0.8750, nDCG@10 0.9344 → 0.9053). The diagnostics
  report a mean rerank multiplier of exactly `1.0000`, i.e. the additive rerank shift is not
  reordering the top-10 on this corpus. Reported, not hidden — see `eval/REPORT.md`.
- Nothing here measures **latency, cost, or behaviour against a live Qdrant/Neo4j**.

## License

MIT — see [LICENSE](LICENSE). Contributions: [CONTRIBUTING.md](CONTRIBUTING.md).
