# Rabbit Hole Mapper

**Research intelligence for topics you can't trust at a glance.**

Point it at a topic. It crawls the web, Reddit, YouTube and papers; extracts atomic claims
with the exact source span that supports each one; builds a knowledge graph in Neo4j; finds
where sources *contradict* each other; and answers questions with graph-grounded RAG that
verifies every citation it gives you.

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
| **6. Answer** | Hybrid retrieval (dense + lexical + graph expansion) feeds a grounded answer; every `[claim:id]` in the output is checked back against the retrieved evidence and marked `verified: true/false`. |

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

**Repository layout** (flat — there is no `apps/` directory):

```
api/            FastAPI app (app/), alembic migrations, Dockerfile
workers/        Celery app, tasks/ (crawl, extraction, contradiction, …), utils/
packages/       three installable local packages + graph-schema (Cypher)
web/            React/Vite SPA — Dockerfile + nginx.conf live here
extension/      Manifest V3 browser extension
infra/docker/   docker-compose.yml, prometheus.yml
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
make migrate                  # alembic upgrade head (the api container also does this)
make seed-schema              # Neo4j constraints + full-text indexes (once per database)
```

Then check it came up honestly:

```bash
curl -s localhost:8000/health | python -m json.tool
```

```json
{
  "status": "ok",
  "service": "rhm-api",
  "version": "0.2.0",
  "environment": "development",
  "auth": "dev-bypass",
  "neo4j": true,
  "llm": { "chat_provider": "openai", "embedding_dim": 1536, "...": "..." }
}
```

Services and ports (all bound to loopback in development):

| Service | URL | Credentials |
|---|---|---|
| API | http://localhost:8000 · docs at `/docs` | dev bypass, no token needed |
| Neo4j browser | http://localhost:7474 | `neo4j` / `rabbitholepass` |
| MinIO console | http://localhost:9001 | `minioadmin` / `minioadmin` |
| Postgres | `localhost:5432` | `rhm` / `rhm`, db `rabbithole` |
| Redis | `localhost:6379` | — |
| Qdrant | http://localhost:6333 | — |
| Web | http://localhost:3000 | see note in *Known issues* |

Create your first rabbit hole:

```bash
curl -s -X POST localhost:8000/api/v1/rabbitholes \
  -H 'Content-Type: application/json' \
  -d '{"topic": "the 1970s copper futures squeeze", "depth": 2, "source_types": ["article", "paper"]}'
```

`depth` is 1–3, `source_types` is any of `article`, `reddit`, `youtube`, `paper`. Progress
streams over `ws://localhost:8000/ws/rabbitholes/{id}`.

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

The web app (once `web/package.json` exists):

```bash
make web                              # vite dev server on :3000
```

Useful targets: `make test`, `make lint`, `make fmt`, `make typecheck`, `make logs SERVICE=api`,
`make clean`. `make help` lists them all.

---

## Configuration

Everything is read from `.env` by `api/app/config.py` (pydantic-settings, `case_sensitive`,
unknown keys ignored). Only an LLM key is strictly required; an **embedding** configuration is
required for ingestion.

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
| `REDIS_URL` | `redis://localhost:6379/0` |
| `CELERY_BROKER_URL` / `CELERY_RESULT_BACKEND` | `redis://localhost:6379/1` / `…/2` |
| `QDRANT_URL` / `QDRANT_API_KEY` | `http://localhost:6333` / empty |
| `S3_ENDPOINT` / `S3_ACCESS_KEY` / `S3_SECRET_KEY` / `S3_BUCKET` / `S3_REGION` | `http://localhost:9000` / `minioadmin` / `minioadmin` / `rabbithole-blobs` / `us-east-1` |

### Auth, limits, observability

| Variable | Default | Notes |
|---|---|---|
| `ENVIRONMENT` | `development` | `development` \| `test` \| `production` |
| `DEBUG` | `false` (`.env.example`: `true`) | Enables `/docs`, `/redoc` and the dev auth bypass |
| `SECRET_KEY` | dev default | Must be changed in production |
| `CORS_ORIGINS` | `["http://localhost:3000"]` | JSON list; no wildcard in production |
| `CLERK_SECRET_KEY` | empty | **Empty + `DEBUG=true` + `ENVIRONMENT=development` ⇒ dev auth bypass** |
| `CLERK_ISSUER` | empty | Required in production; the JWT `iss` claim is verified |
| `CLERK_AUDIENCE` | empty | Verified when set |
| `CLERK_JWKS_URL` | derived from the issuer | Override only if you host JWKS elsewhere |
| `JWKS_CACHE_TTL_SECONDS` | `3600` | Cache TTL; refreshed early on an unknown `kid` |
| `RATE_LIMIT_ENABLED` | `true` | Redis-backed sliding window |
| `RATE_LIMIT_CREATE_PER_HOUR` | `10` | Per user, rabbit-hole creation |
| `RATE_LIMIT_LLM_PER_HOUR` | `50` | Per user, LLM-backed endpoints |
| `MAX_COST_PER_RABBIT_HOLE` | `2.0` | USD ceiling per rabbit hole |
| `RAG_TOP_K` | `12` | Claims sent to the model |
| `RAG_CONTEXT_BUDGET_TOKENS` | `6000` | Evidence budget after rerank |
| `RAG_DENSE_SCORE_FLOOR` | `0.25` | Dense hits below this are discarded |
| `SENTRY_DSN` / `OTEL_EXPORTER_OTLP_ENDPOINT` | empty | Optional; unset = disabled |
| `SERPER_API_KEY` | empty | Optional; article search falls back to DuckDuckGo |
| `REDDIT_CLIENT_ID` / `REDDIT_CLIENT_SECRET` / `REDDIT_USER_AGENT` | empty | Needed for Reddit crawling |

`Settings` refuses to construct when `ENVIRONMENT=production` and any of these hold: `DEBUG=true`,
the default `SECRET_KEY`, a missing `CLERK_SECRET_KEY` or `CLERK_ISSUER`, or a wildcard in
`CORS_ORIGINS`. Fail at boot, not in production.

---

## API surface

All routes below are prefixed `/api/v1` unless marked otherwise. Every route requires a Clerk
bearer token **except** in development with the auth bypass on. Ownership is enforced per
rabbit hole: a UUID you don't own is a 404, not a 403.

| Method | Path | Status | Purpose |
|---|---|---|---|
| `GET` | `/health` | 200 | Reachability + resolved LLM/embedding provider + auth mode |
| `POST` | `/rabbitholes` | 201 | Create a rabbit hole and enqueue ingestion |
| `GET` | `/rabbitholes` | 200 | List yours (newest first, max 200) |
| `GET` | `/rabbitholes/{id}` | 200 | Status, topic, depth, source types |
| `GET` | `/rabbitholes/{id}/graph` | 200 | React-Flow-ready nodes and edges |
| `GET` | `/rabbitholes/{id}/timeline` | 200 | Dated events derived from claims |
| `GET` | `/rabbitholes/{id}/contradictions` | 200 | Adjudicated contradicting claim pairs |
| `POST` | `/rabbitholes/{id}/expand` | 202 | Expand one node further (`node_id`, `depth`) |
| `DELETE` | `/rabbitholes/{id}` | 204 | Delete the row, its graph and its vectors |
| `POST` | `/rabbitholes/{id}/narrative` | 200 | Documentary-style walkthrough |
| `POST` | `/rabbitholes/{id}/devils-advocate` | 200 | Brief arguing the minority reading |
| `POST` | `/chat` | 200 | Graph-grounded RAG answer + verified citations |
| `POST` | `/export/{id}` | 200 | `json` \| `obsidian` \| `pdf` |
| `GET` | `/sources/{id}` | 200 | Source metadata and fetch status |
| `GET` | `/sources/{id}/credibility` | 200 | Credibility breakdown for a source |
| `WS` | `/ws/rabbitholes/{id}` | — | Live ingestion progress |
| `WS` | `/ws/collab/{id}` | — | Multi-user collaboration channel |
| `GET` | `/docs`, `/redoc` | — | OpenAPI UI — **only when `DEBUG=true`** |

Chat request/response:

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

A citation whose claim ID isn't in the retrieved evidence comes back `verified: false`. The
answer is not rewritten — the flag is there so the UI can mark it.

---

## How retrieval works

`api/app/services/retrieval.py` — three arms, fused, reranked, budgeted:

```
 question ──┬─► dense   (Qdrant, cosine, limit 30, floor 0.25)  ─┐
            ├─► lexical (Neo4j full-text, limit 30)              ─┼─► RRF (k=60) ─► graph 1-hop
            └─► graph   (top 6 seeds expanded to neighbours)     ─┘      │
                                                                        ▼
                                              deterministic rerank ─► token budget ─► prompt
```

1. **Dense** — Qdrant is called over its **REST API** via `httpx`, not the SDK (the SDK's
   `search` was replaced by `query_points` in 1.10+, which is exactly the drift that broke this
   repo once). Hits below `RAG_DENSE_SCORE_FLOOR` are dropped before fusion.
2. **Lexical** — a Neo4j full-text query over claim text, so exact names, numbers and rare terms
   still surface when the embedding is fuzzy.
3. **Graph expansion** — the top few seeds are expanded one hop in Neo4j, pulling in
   corroborating and contradicting claims that share an entity but are phrased differently.
4. **RRF fusion** (`k=60`) — rank-based, because cosine scores and BM25 scores are not
   comparable; normalising them is how you get silent quality regressions.
5. **Rerank** — cheap, deterministic scoring on query overlap, source credibility and graph
   proximity. Deterministic on purpose: it's testable.
6. **Budget** — results are trimmed to `RAG_CONTEXT_BUDGET_TOKENS`, keeping the best.
7. **Citation verification** — the model must cite `[claim:<id>]`. Each marker is matched against
   the retrieved set; unknown IDs are reported as unverified, and the response carries both the
   verified claim IDs and the sources they came from.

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
make test                 # python -m pytest tests/ -q
python -m pytest tests eval/tests -q   # includes the evaluation's own tests
```

The suite needs **no external services** — Qdrant and Neo4j are in-memory fakes behind the
`VectorStore` / `GraphStore` protocols, and `tests/conftest.py` pins a deterministic embedding
configuration. `pytest.ini` puts `api/`, `workers/` and the three packages on `sys.path`, so no
install step is required for the tests themselves.

What CI runs on every push and pull request to `main` (`.github/workflows/ci.yml`):

| Job | Command |
|---|---|
| `lint` | `ruff check api workers packages tests eval` + `ruff format --check` over `api workers packages tests` |
| `typecheck` | `mypy` over the three packages + `api/app` |
| `test` | `python -m pytest tests/ -q` (3.12, deps from `api/requirements.txt`, packages editable) — note this does **not** collect `eval/tests`; see *Known issues* |
| `import-check` | `python -c "import app.main"` — resolves every module, dependency and route |
| `prompt-check` | imports `rhm_llm_prompts` and formats every template |
| `docker` | builds `api/Dockerfile` and `workers/Dockerfile` with the repo root as context |

The `import-check` job is the one that would have caught the missing `qdrant-client` / `anthropic`
imports: it fails on a module that can't be resolved, before any request is served.

---

## Troubleshooting

### "No language model is configured" / endpoints return 503

`GET /health` shows `llm.chat_provider: "unconfigured: …"` with the reason. The API starts fine
without an LLM (crawling and graph reads still work); only LLM-backed routes fail, with a 503
whose detail names the problem.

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

# 2. Re-create the collection at the new size — Qdrant cannot resize in place
curl -X DELETE http://localhost:6333/collections/claims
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

`/health` returns `"neo4j": false` and startup logs `api.startup.neo4j_unreachable`. This is
logged, not fatal — the API serves what Postgres can answer, and graph endpoints fail per-request.

- Container not up yet: `docker compose -f infra/docker/docker-compose.yml ps neo4j`.
- Wrong credentials: `NEO4J_AUTH` in compose and `NEO4J_PASSWORD` in `.env` must agree.
- Schema never seeded: graph writes work but full-text search and constraints don't — run
  `make seed-schema`.
- From the host, the bolt URI is `bolt://localhost:7687`; from another container it is
  `bolt://neo4j:7687`.

### Dev auth bypass — and how to prove it's off

With `ENVIRONMENT=development`, `DEBUG=true` and `CLERK_SECRET_KEY` empty, every request runs as
the synthetic dev user (`dev@localhost`); no token is required and `/health` reports
`"auth": "dev-bypass"`. This is deliberate and cannot leak into production: `Settings` refuses to
construct when `ENVIRONMENT=production` and the secret key or issuer is missing, and the bypass
additionally requires `ENVIRONMENT=development`.

To test real auth locally, set `CLERK_SECRET_KEY`, `CLERK_ISSUER` (and `CLERK_AUDIENCE` if your
Clerk app has one), keep `DEBUG=true`, and pass a real token:

```bash
curl -H "Authorization: Bearer $CLERK_JWT" localhost:8000/api/v1/rabbitholes
```

A token minted for a different Clerk application is rejected — `iss` and `aud` are verified, and
JWKS is cached with a TTL and refreshed on an unknown `kid`.

### "Could not enqueue the ingestion job" (503)

The broker is down. `docker compose … ps redis`, `make logs SERVICE=worker-crawler`. The rabbit
hole row is committed *before* dispatch, so a broker outage leaves a `failed` record rather than
losing your request.

---

## Known issues and limitations

Verified against this snapshot by running the thing being described. Where a claim below is a
limitation of *this repository*, the command that demonstrates it is given.

- **`web/` is empty.** `infra/docker/docker-compose.yml` defines a `web` service with
  `context: ../../web`, and `make web` builds the same directory, so both fail: there is no
  `Dockerfile`, no `package.json`, no SPA. (An earlier revision of this section claimed
  `web/Dockerfile` and `web/nginx.conf` were "ready" — they do not exist.) Note for whoever adds
  it: Vite inlines `VITE_API_BASE` at **build** time, so compose must pass it as a build arg, not
  a runtime `environment:` entry.
- **`api/pyproject.toml` and `workers/pyproject.toml` are stale.** They are Poetry manifests that
  nobody installs from: `api/pyproject.toml` pins `fastapi ^0.111`, `httpx ^0.27` and lists
  `httpx-clerk`, while `api/requirements.txt` — what `make install`, the Dockerfile and CI all use
  — pins `fastapi==0.115.6`, `httpx==0.28.1` and has no `httpx-clerk`. Treat
  `requirements.txt` as the source of truth; the Poetry files are historical.
- **CI lint is red at its own pin.** `.github/workflows/ci.yml` installs `ruff==0.8.4`, which
  reports 4 × `UP038` (`isinstance(x, (A, B))` → `A | B`) in `workers/`. Ruff 0.17.8 reports
  nothing, so the fix is to bump the pin. Separately, `ruff.toml` does **not** ignore `F401` or
  `F821`; only `make lint` passes `--ignore E501,F401,F821` on the command line, so CI is
  stricter than the Makefile target and the two disagree about what "lint clean" means.
- **CI does not collect the evaluation's own tests.** `pytest.ini` sets `testpaths = tests`, and
  the `test` job runs `python -m pytest tests/ -q`, so `eval/tests/` is never collected by CI. The
  evaluation itself is run by a separate `cd eval && python run_eval.py --strict` step, which does
  **not** run the negative control (`--baseline term-overlap`); that step is the one that would
  fail if the golden set became gameable again, so it should be added to CI.
- **`workers/requirements.txt` does not list `pydantic`,** although `rhm_shared_types.models` —
  imported by every task module — requires it. The worker image installs the local packages with
  `--no-deps`, so a worker container can fail at import time. Unfixed; owned by the worker image
  work.
- **The browser extension's `seed_url` is silently dropped.** `RabbitHoleCreate` accepts only
  `topic`, `depth` and `source_types`; `extension/background.js` sends `seed_url` and Pydantic
  ignores unknown keys by default, so crawling starts from the topic, not the page you
  right-clicked.
- **Collaboration is a channel, not a feature.** `/ws/collab/{id}` fans frames out to the other
  peers on the channel (origin ids are filtered out). There is no CRDT, no presence model and no
  conflict resolution.
- **Cost control is a ceiling, not a meter.** `MAX_COST_PER_RABBIT_HOLE` is compared against
  recorded spend before the next stage is enqueued; it does not abort a crawl already in flight.
- **Crawler coverage depends on optional keys.** Without `SERPER_API_KEY`, article search falls
  back to scraping DuckDuckGo's HTML endpoint (thinner, more fragile results); without
  `REDDIT_CLIENT_ID`/`REDDIT_CLIENT_SECRET`, `reddit` sources are skipped.
- **`mypy` runs with carve-outs.** `--ignore-missing-imports` (no `py.typed` in the local
  packages, no stubs for `boto3`/`reportlab`/`jose`), `api/app/services/export.py` is excluded, and
  the `assignment` error code is disabled in the Makefile target. CI's `mypy packages/ api/app
  --ignore-missing-imports` is looser than the Makefile's `make typecheck`.
- **`docs/ARCHITECTURE.md` still contains an `apps/`-era paragraph** (it opens by saying the layout
  is flat and that an earlier revision said otherwise), so read it with that in mind. `docs/` is
  otherwise current.

---

## Verification

What is actually checked, and — more usefully — what is not. Numbers below are from the commands
shown, run in this checkout.

### The test suite

```bash
python -m pytest tests/ eval/tests -q      # 421 passed, 1 xfailed
python -m pytest tests eval/tests -q --cov=api --cov-report=term   # 62% of api/
```

- **No network, no database, no API keys.** Every store is an in-memory fake behind the
  `VectorStore` / `GraphStore` protocols; auth tests mint JWTs locally against a throwaway RSA key
  and stub the JWKS cache; route tests drive the real ASGI app through `httpx.ASGITransport` with
  `dependency_overrides`. Redis-backed rate limiting is disabled in the route tests.
- **Coverage of `api/`: 62%** (measured; 32% before the route-level, tenant-isolation and
  WebSocket-auth tests were added). Routers went from 0% to 52–89% (`rabbit-holes` 58%,
  `chat` 89%), `app/main.py` 0% → 65%, `app/metrics.py` 0% → 54%, `app/deps.py` 0% → 83%,
  `app/db/models.py` 0% → 100%.
- **Not covered:** `api/app/routers/ws.py` is only 22% (the socket hub's pump loops need a live
  Redis pub/sub), `services/export.py` 20%, `services/narrator.py` 30%, `telemetry.py` 32%,
  `pubsub.py` 32%; `workers/` and the Alembic migration are not tested at all from this suite.
- **One xfail, strict:** `tests/api/test_ws_auth.py::test_token_with_no_expiry_is_rejected`. A
  token with no `exp` claim currently authenticates, because `python-jose` only validates `exp`
  when it is present and `authenticate_websocket` never requires it. The test states the correct
  contract; it is marked `xfail(strict=True)` so it turns red the day it starts passing (i.e. when
  the auth code is fixed) and must then be un-marked. It is an application defect, not a test
  defect.

### The retrieval evaluation

```bash
python eval/run_eval.py                          # full hybrid + gate
python eval/run_eval.py --baseline term-overlap  # the negative control
python eval/run_eval.py --all                    # ablations + control side by side
```

**What it does prove.** On a 65-claim, 3-topic, 42-question golden set (22 of them phrased without
their target's distinctive vocabulary), the shipped pipeline clears floors of recall@1 0.70,
recall@5 0.90, MRR 0.80 and nDCG@10 0.80, while a trivial term-overlap sort scores 0.4861 / 0.7361
/ 0.6321 / 0.6816 and fails them. `--baseline term-overlap` asserts that gap on every run: if the
trivial ranker ever clears a ranking floor, the evaluation exits non-zero and says the golden set
is too easy. That is the property the previous evaluation lacked — it was measured by a benchmark
that a bag of words could pass.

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
- **Citations are checked for existence, not support.** `RAGService` verifies that a cited claim id
  was retrieved; it does not verify that the claim supports the sentence. Citation precision here
  therefore measures "did the answer cite something acceptable", not grounded entailment.
- **The graph arm contributes nothing measurable on this set.** `--all` shows the `no-graph`
  ablation at the same recall as full-hybrid and *higher* citation precision: the graph arm's
  neighbours are mostly noise at the shipped weight. Reported, not hidden — see `eval/REPORT.md`.
- Nothing here measures **latency, cost, or behaviour against a live Qdrant/Neo4j**.

## License

MIT — see [LICENSE](LICENSE). Contributions: [CONTRIBUTING.md](CONTRIBUTING.md).
