# Rabbit Hole Mapper — Operations Runbook

Everything an on-call engineer needs for this stack: how to deploy it, roll it,
scale it, rotate its keys, back it up, and what to do when a page fires.

Written against the real repository layout (`api/`, `workers/`, `packages/`,
`web/`, `extension/`, `infra/`, `deploy/`, `scripts/`, `eval/`, `docs/`,
`tests/`) — the flat tree, which is what builds and what `docs/ARCHITECTURE.md`
now documents.

---

## 1. The stack in one table

| Service | Compose service | Image / build | Port (internal) | What breaks without it |
|---|---|---|---|---|
| API gateway | `api` | `api/Dockerfile`, context = repo root | 8000 | Everything user-facing: 5xx on all routes |
| Crawl worker | `worker-crawler` | `workers/Dockerfile` | — | Crawl queue fills; no new sources |
| Extraction worker | `worker-extraction` | `workers/Dockerfile` | — | No claims; graph stops growing |
| Contradiction worker | `worker-contradiction` | `workers/Dockerfile` | — | No CONTRADICTS edges; no credibility scores |
| Frontend | `web` | `web/Dockerfile` | 80 | Blank page |
| Postgres | `postgres` | `postgres:16-alpine` | 5432 | Rabbit holes, jobs, billing: all writes 5xx |
| Neo4j | `neo4j` | `neo4j:5.20-community` | 7687 / 7474 | Graph reads fail; `/health` reports `neo4j: false` |
| Redis | `redis` | `redis:7-alpine` | 6379 | Broker + result backend gone: nothing is queued |
| Qdrant | `qdrant` | `qdrant/qdrant:v1.12.4` | 6333 / 6334 | Retrieval empty → chat answers "no evidence" |
| MinIO | `minio` | `minio/minio` | 9000 / 9001 | Raw blobs 404; exports fail |
| Prometheus | `prometheus` (**prod compose only**) | `prom/prometheus:v2.55.1` | 9090 | No metrics, no alerts |
| Grafana | `grafana` (**prod compose only**) | `grafana/grafana:11.3.0` | 3000 (published 3001) | No dashboards |

`infra/docker/docker-compose.yml` (the dev file) has no `prometheus` or `grafana`
service at all; they exist only in `docker-compose.prod.yml`. Every other row is
in both files.

Port publishing differs per service. The datastores are bound to `127.0.0.1` in
the dev file and stay that way in the prod override, but the API and the web
container are published on **all** interfaces (`8000:8000`, `3000:80`) in both
files. Put a proxy in front, or add `ports: !reset []` per service, before
exposing a host to the internet.

Queues are **crawl**, **extraction**, **contradiction**. One worker service per
queue — never collapse them, or a slow crawl blocks contradiction adjudication.

Shorthand used below, from `infra/docker/`:

```bash
alias dc='docker compose -f docker-compose.yml -f docker-compose.prod.yml'
```

Every `dc …` command in this document means that full two-file invocation.
Running `docker compose up` without the override gives you the **development**
stack: `--reload`-friendly, no resource limits, no Prometheus, and development
credential defaults.

---

## 2. Before you deploy anything

`api/app/config.py` refuses to start when `ENVIRONMENT=production` and any of
these is true. Get them right before the first deploy, not after —
`_production_guards` rejects exactly nine conditions:

| Check | Fix |
|---|---|
| `DEBUG=true` | set `DEBUG=false` |
| `SECRET_KEY` still starts with `dev-secret-key` | `openssl rand -hex 32` |
| `CLERK_SECRET_KEY` empty | set it (Clerk dashboard → API keys) |
| `CLERK_ISSUER` empty | set it (e.g. `https://your-app.clerk.accounts.dev`) |
| `CORS_ORIGINS` contains `*` | list the real origins: `["https://app.example.com"]` |
| `CORS_ORIGINS` has no non-blank origin | same |
| `REQUIRE_TOKEN_AZP=false` | leave it `true`; it binds the token to an allowed origin |
| `NEO4J_PASSWORD` still `rabbitholepass` | set a real password |
| `S3_SECRET_KEY` still `minioadmin` | set a real secret |

`infra/docker/docker-compose.prod.yml` additionally turns the secrets into
*required variables* (`${VAR:?message}`), so a missing one fails the stack before
any container starts rather than booting an insecure API. The required set is:
`POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `NEO4J_PASSWORD`,
`REDIS_PASSWORD`, `QDRANT_API_KEY`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`,
`SECRET_KEY`, `CLERK_SECRET_KEY`, `CLERK_ISSUER`, `CORS_ORIGINS` and
`GRAFANA_ADMIN_PASSWORD`. `DEBUG` and `REQUIRE_TOKEN_AZP` are *not* interpolated
variables: the prod file pins `DEBUG: "false"` and the guard rejects a false
`REQUIRE_TOKEN_AZP`, so a shell that exports either cannot weaken the deploy.

```
$ dc up -d
error while interpolating services.api.environment.SECRET_KEY:
required variable SECRET_KEY is missing a value: ...
```

---

## 3. First deploy

### 3.1 Single host / VM (Docker Compose)

```bash
git clone <repo> && cd rabbit-hole-mapper
cp .env.example .env
$EDITOR .env          # ENVIRONMENT=production, DEBUG=false, the 5 checks above,
                      # POSTGRES_PASSWORD, NEO4J_PASSWORD, S3_ACCESS_KEY/SECRET_KEY,
                      # GRAFANA_ADMIN_PASSWORD, CORS_ORIGINS, PUBLIC_API_URL
chmod +x scripts/*.sh

cd infra/docker
dc up -d postgres neo4j redis qdrant minio minio-init   # datastores first
dc up -d api                                           # runs `alembic upgrade head` on boot
dc up -d worker-crawler worker-extraction worker-contradiction web
dc up -d prometheus grafana

cd ../..
python packages/graph-schema/init_schema.py    # Neo4j constraints + full-text indexes, once
scripts/smoke.sh --base-url http://localhost:8000
```

`init_schema.py` is a **one-time** step per Neo4j database. Skipping it does not
fail loudly: constraints are simply absent, so duplicate nodes and orphan claims
become possible.

Verify the observability layer came up:

```bash
curl -fsS http://localhost:9090/-/ready                 # Prometheus
curl -fsS http://localhost:9090/api/v1/targets \
  | python3 -c 'import json,sys;[print(t["labels"]["job"], t["health"]) for t in json.load(sys.stdin)["data"]["activeTargets"]]'
open http://localhost:3001                              # Grafana, login from GRAFANA_ADMIN_PASSWORD
```

### 3.2 Fly.io

Two apps: `rhm-api` and `rhm-worker` (`deploy/api.fly.toml`,
`deploy/worker.fly.toml`). Deploy **from the repository root** so the build
context includes `packages/`:

```bash
fly apps create rhm-api
fly apps create rhm-worker

# Non-secret config lives in the toml; secrets never do.
fly secrets set --app rhm-api \
  SECRET_KEY="$(openssl rand -hex 32)" \
  CLERK_SECRET_KEY=sk_live_... CLERK_ISSUER=https://your-app.clerk.accounts.dev \
  DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/rabbithole \
  SYNC_DATABASE_URL=postgresql://user:pass@host:5432/rabbithole \
  NEO4J_URI=bolt+s://xxxx.databases.neo4j.io NEO4J_PASSWORD=... \
  REDIS_URL=redis://... CELERY_BROKER_URL=redis://.../1 CELERY_RESULT_BACKEND=redis://.../2 \
  QDRANT_URL=https://... QDRANT_API_KEY=... \
  S3_ENDPOINT=https://... S3_ACCESS_KEY=... S3_SECRET_KEY=... \
  ANTHROPIC_API_KEY=... EMBEDDING_PROVIDER=voyage VOYAGE_API_KEY=...

fly secrets set --app rhm-worker \
  SYNC_DATABASE_URL=postgresql://... NEO4J_URI=bolt+s://... NEO4J_PASSWORD=... \
  CELERY_BROKER_URL=redis://.../1 CELERY_RESULT_BACKEND=redis://.../2 \
  QDRANT_URL=https://... QDRANT_API_KEY=... \
  S3_ENDPOINT=https://... S3_ACCESS_KEY=... S3_SECRET_KEY=... \
  ANTHROPIC_API_KEY=... EMBEDDING_PROVIDER=voyage VOYAGE_API_KEY=...

fly deploy . --config deploy/api.fly.toml      # release_command runs alembic upgrade head
fly deploy . --config deploy/worker.fly.toml

scripts/smoke.sh --base-url https://rhm-api.fly.dev
```

Notes that cost an hour if you learn them the hard way:

* **The worker app runs one queue.** `deploy/worker.fly.toml` declares a single
  process group, `crawl`. `extraction` and `contradiction` have no deployed
  consumer until you add process groups (a commented example is in the toml) or
  a second app — so a fresh Fly deploy crawls but never extracts. Check with
  `fly scale show --app rhm-worker` before wondering why nothing is claimed.
* `fly deploy .` — the `.` matters. With no positional argument the build
  context is `deploy/` and every `COPY api/...` fails.
* The API's `release_command = "alembic upgrade head"` runs in a throwaway
  machine before traffic moves. A failed migration aborts the deploy and leaves
  the old version serving.
* On Fly, Prometheus and Grafana are **not** part of these two apps. Point
  Grafana Cloud (or a self-hosted Prometheus) at
  `https://rhm-api.fly.dev/metrics` with a bearer token via a proxy, or run the
  compose observability stack on a separate host. `/metrics` is unauthenticated
  by design inside the private network — do not expose it publicly without a
  proxy in front.

---

## 4. Rolling a new image

### Compose

```bash
git pull
cd infra/docker
dc build api worker-crawler worker-extraction worker-contradiction web
dc up -d --no-deps api                    # api first: it runs the migration
(cd ../.. && scripts/smoke.sh)            # from infra/docker, the scripts live two levels up
dc up -d --no-deps worker-crawler worker-extraction worker-contradiction
dc up -d --no-deps web
```

Why that order: the API applies the migration, so it must come first. Workers
next — they may reference new columns. `web` last, because the frontend is the
thing users look at.

Rolling a worker while a task is in flight is safe: `task_acks_late=True` and
`task_reject_on_worker_lost=True` mean an unfinished task is redelivered. The
cost is a duplicate crawl, not a lost one.

### Fly

```bash
fly deploy . --config deploy/api.fly.toml
fly deploy . --config deploy/worker.fly.toml
scripts/smoke.sh --base-url https://rhm-api.fly.dev
```

`strategy = "rolling"` plus `min_machines_running = 1` means at least one
machine keeps serving during the rollout. If the new release is bad:

```bash
fly releases --app rhm-api            # find the previous version number
fly deploy --app rhm-api --image <previous-image-ref>   # or: fly releases rollback
```

A rollback does **not** undo a migration. If the release contained a destructive
migration, restore from backup (§8) — that is the only real way back.

---

## 5. Running migrations

Alembic lives in `api/alembic`, config in `api/alembic.ini`. Migrations run
automatically: the compose `api` command starts with `alembic upgrade head`, and
the Fly API app has `release_command = "alembic upgrade head"`.

Manually (e.g. after a migration fails halfway):

```bash
# compose
cd infra/docker && dc exec api alembic upgrade head
cd infra/docker && dc exec api alembic current
cd infra/docker && dc exec api alembic history --verbose

# Fly
fly ssh console --app rhm-api -C "alembic upgrade head"
fly ssh console --app rhm-api -C "alembic current"
```

Rules:

* **Take a backup before a migration you did not write.** `scripts/backup.sh --skip-neo4j`.
* Never edit an applied migration file; add a new revision.
* `alembic downgrade` is only safe if the revision implements `downgrade()` —
  check before you rely on it.
* Workers do not run migrations. If the API is down, migrations do not run
  either; that is why the api service owns them.

---

## 6. Scaling workers per queue

The three queues have completely different bottlenecks. Scale them separately.

| Queue | Bottleneck | Signal to scale | Compose command | Fly command |
|---|---|---|---|---|
| `crawl` | Network + CPU (trafilatura, Chromium fallback) | `celery_queue_length{queue="crawl"}` rising, queue > 200 for 15m | `dc up -d --scale worker-crawler=3` | `fly scale count crawl=3 --app rhm-worker` |
| `extraction` | LLM latency + embedding API | `celery_queue_length{queue="extraction"}` rising, or extraction job latency in `jobs` | `dc up -d --scale worker-extraction=4` | separate app / process group |
| `contradiction` | LLM cost (the quality-tier model, whatever `LLM_MODEL_QUALITY` resolves to) | queue depth **and** `billing_usage` spend rate | `dc up -d --scale worker-contradiction=2` | separate app / process group |

Compose caveat: `--scale worker-crawler=3` overrides the container name, so the
scaled instances are not addressable by the fixed name `worker-crawler`. That is
fine — nothing connects *to* a worker; they all pull from Redis.

Caveat on the signals themselves: `celery_queue_length` has no producer (no
celery/redis exporter is deployed — see §11 and §13), so scale on the Redis list
lengths below, not on that metric.

Per-queue concurrency is in each service's `command` (`-c 4` for crawl, `-c 2`
for the other two). Raising concurrency on the crawl queue mostly raises memory
(Chromium); raising it on contradiction mostly raises spend.

**Never** point two process groups at the same queue with different `-c` values
and expect predictable throughput — Celery has no per-queue rate limit here.

To see what is actually queued (no exporter required):

```bash
dc exec redis redis-cli -n 1 llen crawl
dc exec redis redis-cli -n 1 llen extraction
dc exec redis redis-cli -n 1 llen contradiction
dc exec worker-crawler celery -A workers.celery_app inspect active
dc exec worker-crawler celery -A workers.celery_app inspect reserved
```

The broker is Redis db 1 (`CELERY_BROKER_URL=redis://redis:6379/1`), and each
queue is a LIST named after the queue.

---

## 7. Rotating secrets

### 7.1 LLM provider key

The LLM client speaks plain HTTP to whatever provider is configured
(`ANTHROPIC_API_KEY`, `OPENAI_API_KEY` + `OPENAI_BASE_URL`, or a local
`OLLAMA_BASE_URL`), so rotation is a config change plus a restart — no image
rebuild.

```bash
# 1. Create the new key at the provider; keep the old one valid for now.
# 2. Update it:
#    compose: edit .env (ANTHROPIC_API_KEY=...), then
cd infra/docker && dc up -d api worker-crawler worker-extraction worker-contradiction
#    fly:
fly secrets set --app rhm-api ANTHROPIC_API_KEY=sk-ant-new
fly secrets set --app rhm-worker ANTHROPIC_API_KEY=sk-ant-new
# 3. Verify the API resolved a provider (this is what /health reports):
curl -fsS http://localhost:8000/health | python3 -m json.tool | grep -A5 '"llm"'
# 4. Revoke the old key at the provider.
```

`/health` returns the resolved provider map; `"chat_provider": "unconfigured…"`
means the key is missing or the provider name is misspelled. Watch
`llm_tokens_total` resume on the dashboard — if it stays flat, the workers did
not pick up the new value.

Also rotate `EMBEDDING_PROVIDER`'s key the same way, and remember: changing the
embedding **model** changes the vector dimension, which requires re-creating the
Qdrant collection and re-embedding. That is a migration, not a rotation.

### 7.2 Clerk keys

Clerk has a publishable key (frontend, public) and a secret key (backend). The
API verifies JWTs against `CLERK_ISSUER` and fetches JWKS from the issuer's
well-known endpoint unless `CLERK_JWKS_URL` overrides it; the JWKS is cached for
`JWKS_CACHE_TTL_SECONDS` (default 3600).

```bash
# 1. Clerk dashboard -> API keys -> roll the secret key (Clerk supports overlap).
# 2. Update the backend:
#    compose: .env -> CLERK_SECRET_KEY=sk_live_new ; then
cd infra/docker && dc up -d api
#    fly:
fly secrets set --app rhm-api CLERK_SECRET_KEY=sk_live_new
# 3. Update the frontend build (publishable key is baked into the bundle):
cd web && npm run build && cd ../infra/docker && dc build web && dc up -d web
# 4. Verify a real token works end to end:
scripts/smoke.sh --base-url https://api.example.com --token "$(cat /tmp/test.jwt)"
```

If you rotate `CLERK_ISSUER` (i.e. you moved to a custom domain), existing tokens
signed by the old issuer are rejected immediately. Expect a short 401 burst and
tell support. Because the JWKS is cached for an hour, a *JWKS URL* change needs
an API restart; a *key* rotation does not (the cache is keyed by `kid` and
refetches on an unknown `kid`).

Never put a Clerk secret key or an LLM key in `deploy/*.fly.toml`, in
`docker-compose*.yml`, or in `.env.example`. `fly secrets` and `.env` (which is
`.dockerignore`d and git-ignored) are the only two places.

---

## 8. Backups

### 8.1 Taking one

```bash
scripts/backup.sh                                   # -> backups/rhm-<UTC timestamp>/
scripts/backup.sh --out /mnt/backups --keep 14      # elsewhere, prune after 14 days
scripts/backup.sh --dry-run                         # print the plan, change nothing
scripts/backup.sh --skip-neo4j                      # no Neo4j downtime
```

What you get:

```
backups/rhm-20261220T031500Z/
├── postgres/rabbithole.dump      pg_dump --format=custom
├── neo4j/neo4j.dump              neo4j-admin database dump
├── qdrant/<name>.snapshot        Qdrant collection snapshot
├── minio/rabbithole-blobs/…      bucket mirror (only if `mc` is installed)
├── MANIFEST.txt                  what/when/where
└── SHA256SUMS                    integrity check
```

Two things to know:

* **Neo4j community has no online backup.** `neo4j-admin database dump` requires
  the database to be stopped, so the script stops the container, dumps through a
  throwaway container that mounts the same volume, and starts it again. The API
  keeps serving but every graph read fails for that window (typically < 1 min for
  a small graph). Use `--skip-neo4j` if that is unacceptable and take a
  filesystem snapshot of the `neo4j_data` volume instead.
* **`mc` is optional.** Without it the bucket is skipped with a warning, and
  `s3_blob_key` rows in Postgres will point at objects you no longer have.

Ship the directory off the host. A backup that lives only on the machine it
backs up is not a backup:

```bash
tar -czf rhm-$(date -u +%Y%m%d).tar.gz -C backups rhm-20261220T031500Z
aws s3 cp rhm-$(date -u +%Y%m%d).tar.gz s3://offsite-backups/   # or rclone, or fly ssh sftp get
```

### 8.2 Restoring one

```bash
scripts/restore.sh --from backups/rhm-20261220T031500Z --dry-run   # plan first, always
scripts/restore.sh --from backups/rhm-20261220T031500Z             # asks: type "restore"
scripts/restore.sh --from backups/rhm-20261220T031500Z --yes       # unattended
scripts/restore.sh --from rhm-20261220.tar.gz --only postgres      # one component
```

It restores Postgres (`pg_restore --clean --if-exists`), Neo4j
(`database load --overwrite-destination`, container stopped), Qdrant (snapshot
upload with `priority=snapshot`) and MinIO (`mc mirror --overwrite`).

After a restore:

1. `curl -fsS http://localhost:8000/health | python3 -m json.tool` — expect
   `status: ok`, `neo4j: true`.
2. `scripts/smoke.sh`.
3. Check counts line up with the backup's MANIFEST:
   `dc exec postgres psql -U rhm -d rabbithole -c 'select status, count(*) from rabbit_holes group by 1;'`
4. If Qdrant was restored from an older snapshot than Postgres, some claims in
   the graph will not be retrievable. Re-run extraction for those rabbit holes;
   vectors are never backfilled automatically.

**Quarterly drill:** restore the latest backup into a scratch stack and run the
smoke test against it. A restore path nobody has executed is a hope, not a plan.

---

## 9. Reading the dashboards

Grafana → folder *Rabbit Hole Mapper* → **Rabbit Hole Mapper — Overview**
(`http://localhost:3001`, datasource `prometheus`). The `Datasource` variable at
the top switches target; it defaults to the provisioned Prometheus.

The dashboard is a file: `infra/grafana/dashboards/rhm-overview.json`. Editing
it in the UI is disabled — edit the JSON, restart Grafana
(`dc up -d --force-recreate grafana`).

### Row 1 — API health

| Panel | Metric | Healthy | Investigate when |
|---|---|---|---|
| Request rate by route | `sum by (route) (rate(http_requests_total[5m]))` | Steady, matches traffic | Flat zero while users complain → scrape or auth failure |
| 5xx error rate | `rate(http_requests_total{status=~"5.."}) / rate(http_requests_total)` | < 0.1% | > 1% → Postgres/Neo4j/LLM (§10) |
| Latency p95 by route | `histogram_quantile(0.95, …http_request_duration_seconds_bucket)` | < 200 ms on non-LLM routes | > 1 s → Neo4j query time or pool exhaustion |

`route` is the **route template** (`/api/v1/rabbitholes/{rabbit_hole_id}`), never
a concrete path, so cardinality stays flat. `unmatched` means 404s.

### Row 2 — Pipeline

| Panel | Metric | Notes |
|---|---|---|
| Rabbit holes by status | `rabbit_holes_total{status}` | A gauge that nothing sets: `set_rabbit_holes_by_status()` exists in `api/app/metrics.py` but has no caller, so this panel is empty by construction |
| Claims ingested (1h) | `increase(claims_total[1h])` | `record_claims()` has no caller either — the extraction worker never touches the API's registry. Expect a flat zero |
| Contradictions found (1h) | `increase(contradictions_total[1h])` | Same: `record_contradictions()` is never called. Zero here does **not** mean sources agree |
| Unverified citations (1h) | `increase(citation_unverified_total[1h])` | This one **is** wired: `RAGService` calls `record_unverified_citations()` |

### Row 3 — LLM

| Panel | Metric | Notes |
|---|---|---|
| Tokens / min by model | `rate(llm_tokens_total{model,kind})` | `record_llm_tokens()` has no caller anywhere in `api/`, `workers/` or `packages/`, so this panel is empty |
| Cumulative LLM spend | `sum(llm_cost_usd_total)` | `record_llm_cost()` likewise has no caller — the counter is always 0 |
| LLM spend last 24h | `sum(increase(llm_cost_usd_total[24h]))` | Same source, same gap. `billing_usage` in Postgres is the only real spend record |
| RAG outcomes (1h) | `increase(rag_queries_total{outcome})` | Wired: `_record_outcome()` in `services/rag.py` increments it with `answered` / `no_evidence` / `degraded` |

Rule of thumb for cost: `MAX_COST_PER_RABBIT_HOLE` defaults to $2.00 and is
checked before the next stage is enqueued. There is no measured per-hole spend
figure in this repository, so treat any "typical cost" number as unmeasured;
read `billing_usage` for what a hole actually cost.

---

## 10. Alerts — what each one means and the first three things to check

Alert definitions live in `infra/prometheus/alerts.yml`, which is the only rules
file the prod compose mounts. Rules are validated with `promtool check rules`;
reload them without a restart via `curl -X POST http://localhost:9090/-/reload`.

**Only four rules are live:**

| Rule | Expression source | Notes |
|---|---|---|
| `ApiDown` | `up{job="rhm-api"} == 0` for 2m | fires |
| `ApiHighErrorRate` | 5xx share over 5m | fires |
| `ApiLatencyP99High` | p99 from `http_request_duration_seconds_bucket` | fires |
| `CitationVerificationFailureRateHigh` | `citation_unverified_total` rate | fires |

Everything else in this section is a **playbook for a rule that does not exist
yet**. `WorkerQueueBacklog`, `WorkerQueueBacklogCritical`,
`RabbitHoleFailureRateHigh`, `Neo4jDown`, `PostgresDown`, `QdrantDown`,
`DiskSpaceLow`, `DiskSpaceCritical`, `LlmSpendHigh` and `LlmSpendCritical` are
commented out in `infra/prometheus/alerts.todo.yml`, each labelled with the
prerequisite it is missing. They cannot fire, and no alert will page you for
them.

**Read this first:** even once enabled, alerts that reference `job="neo4j"`,
`job="postgres"`, `job="qdrant"`, `job="node"` or `celery_queue_length` are
**inert** until the matching exporter is scraped (see the commented block in
`infra/prometheus/prometheus.yml`). They produce no series, so they never fire.
An absent exporter is not an alarm; it is a gap — the gaps are listed in §13.

### Alert: ApiDown

`up{job="rhm-api"} == 0` for 2m — the API is not answering scrapes at all.

```bash
dc ps api && dc logs --tail=100 api                     # is it even running?
curl -sS -m 5 http://localhost:8000/health              # process alive but unhealthy?
dc exec api curl -fsS http://localhost:8000/metrics | head -5   # /metrics itself broken?
```

Most likely: the container is restarting in a loop because `config.py` rejected
the production config (look for `unsafe production configuration` in the logs),
or `setup_metrics()` is not called so `/metrics` 404s while `/health` works.

### Alert: ApiHighErrorRate

`5xx / all requests > 5%` for 5m.

```bash
dc logs --tail=200 api | grep -i 'api.unhandled\|Traceback' | tail -20
curl -sS http://localhost:8000/health | python3 -m json.tool    # neo4j false?
dc exec postgres psql -U rhm -d rabbithole -c 'select count(*) from pg_stat_activity;'
```

Then narrow by route on the dashboard: errors concentrated on graph routes point
at Neo4j; on write routes at Postgres; on `/chat`, `/narrative`,
`/devils-advocate` at the LLM provider (rate limit or bad key).

### Alert: ApiLatencyP99High

`p99 > 2s` for 10m on non-LLM routes (chat/narrative/devils-advocate/export are
excluded — they block on an LLM round-trip and are legitimately slow).

```bash
dc exec neo4j cypher-shell -u neo4j -p "$NEO4J_PASSWORD" 'CALL dbms.listQueries() YIELD query, elapsedTime ORDER BY elapsedTime DESC LIMIT 5'
dc logs --tail=200 api | grep -i 'slow\|timeout'
dc exec redis redis-cli -n 0 info stats | grep -i 'evicted\|rejected'
```

Common causes: a missing index on a `MATCH` in `GraphService` (check
`init_schema.py` ran), Postgres pool exhaustion under concurrency, or Redis
`maxmemory-policy allkeys-lru` evicting hot keys.

### Playbook: WorkerQueueBacklog (rule disabled)

`celery_queue_length{queue} > 200` for 15m (or > 1000 for 30m, critical).
**Requires a Celery/Redis exporter** — the rule is commented out in
`alerts.todo.yml` and the scrape job is commented out in `prometheus.yml`; see §11.

```bash
dc exec redis redis-cli -n 1 llen crawl                 # actual queue depth, no exporter needed
dc logs --tail=100 worker-crawler
dc exec worker-crawler celery -A workers.celery_app inspect active
```

If depth is high and `inspect active` is empty, the worker is not consuming at
all (crash loop, wrong queue name, wrong broker URL). If tasks are active but
never finish, look for a hung Playwright page or a crawler with no timeout.
Scale out (§6) *and* find the stuck task — scaling alone just buys time.

### Playbook: RabbitHoleFailureRateHigh (rule disabled)

`> 20%` of rabbit holes in `status=failed` for 30m.

```bash
dc exec postgres psql -U rhm -d rabbithole -c "select status, count(*) from rabbit_holes group by 1;"
dc exec postgres psql -U rhm -d rabbithole -c "select job_type, error_message, count(*) from jobs where status='failed' group by 1,2 order by 3 desc limit 10;"
dc logs --tail=200 worker-extraction | grep -i error | tail -20
```

Usual suspects: embedding provider unconfigured (`embedding_dimension()` raises,
so Qdrant upserts fail), `EMBEDDING_DIM` disagreeing with the model, or a crawler
returning nothing so no claims are extracted.

### Playbook: Neo4jDown (rule disabled)

`up{job="neo4j"} == 0` for 3m (needs `NEO4J_server_metrics_prometheus_enabled`,
which `docker-compose.prod.yml` sets).

```bash
curl -sS http://localhost:8000/health | python3 -m json.tool | grep neo4j
dc ps neo4j && dc logs --tail=100 neo4j
dc exec neo4j cypher-shell -u neo4j -p "$NEO4J_PASSWORD" 'RETURN 1'
```

An OOM kill is the common cause — the compose file caps heap at 1G and page
cache at 512m, and the container limit is 2560M. If it OOM-killed, raise the
limit before restarting, or it will happen again mid-query.

### Playbook: PostgresDown (rule disabled)

`up{job="postgres"} == 0` for 3m (needs postgres_exporter).

```bash
dc ps postgres && dc logs --tail=100 postgres
dc exec postgres pg_isready -U rhm -d rabbithole
df -h /var/lib/docker                                   # a full disk panics Postgres
```

Postgres rarely "just stops": it is disk full, OOM, or a corrupt volume after an
unclean shutdown. Do not `docker compose down -v` — that deletes the volume.

### Playbook: QdrantDown (rule disabled)

`up{job="qdrant"} == 0` for 3m.

```bash
curl -fsS http://localhost:6333/healthz
dc logs --tail=100 qdrant
curl -fsS http://localhost:6333/collections/claims | python3 -m json.tool
```

Recoverable without data loss: the graph is intact. While Qdrant is down, chat
answers degrade to `outcome="no_evidence"` and extraction cannot upsert. Watch
that panel — a spike there right after a Qdrant restart is expected; a spike with
Qdrant healthy means the collection is missing or at the wrong dimension.

### Playbook: DiskSpaceLow (rule disabled)

`< 15%` free on a mounted filesystem for 10m (`< 5%` = critical).

```bash
df -h
docker system df
du -sh /var/lib/docker/volumes/* | sort -h | tail -5
```

Growth lives in `neo4j_data`, `qdrant_data`, `postgres_data`, `minio_data` and
`prometheus_data`. Prometheus is the usual culprit — its retention is
`PROMETHEUS_RETENTION` (default `15d`). Lower it and restart Prometheus before
deleting anything else. Never delete a data volume to make space.

### Playbook: LlmSpendHigh (rule disabled)

`increase(llm_cost_usd_total[1h]) > $25` (warning), `> $200/24h` (critical).

```bash
curl -sS 'http://localhost:9090/api/v1/query?query=sum%20by%20(model)%20(increase(llm_cost_usd_total[1h]))' | python3 -m json.tool
dc exec postgres psql -U rhm -d rabbithole -c "select model, sum(cost_usd) from billing_usage where created_at > now() - interval '1 hour' group by 1 order by 2 desc;"
dc exec postgres psql -U rhm -d rabbithole -c "select rabbit_hole_id, sum(cost_usd) c from billing_usage group by 1 order by c desc limit 5;"
```

`billing_usage` is the durable record; the metric is a process counter. If one
rabbit hole dominates, its contradiction run is looping. `MAX_COST_PER_RABBIT_HOLE`
is a *setting*, not a guard — the caller must check it. If spend is running away
and you cannot find the loop, rotate the provider key (§7.1) to stop the bleed,
then investigate.

### Alert: CitationVerificationFailureRateHigh

More than 0.5 unverified citations per answered query over 15m — the model is
emitting `[claim:ID]` references that were never retrieved.

```bash
dc logs --tail=200 api | grep 'rag.answered' | tail -20     # logs retrieved/cited/unverified per answer
dc exec api env | grep RAG_                                    # RAG_CONTEXT_BUDGET_TOKENS is the live one
git log --oneline -5 -- packages/llm-prompts/                   # did a prompt version change?
```

Note that `verified: false` now means one of two things: the id was never retrieved, **or** it
was retrieved but shares no significant term with the sentence it is attached to
(`RAGService.citation_verdicts`). `rag.citation_unsupported` is logged at WARNING for the
second case, so grep that too. `RAG_TOP_K` and `RAG_DENSE_SCORE_FLOOR` are in `Settings` but
read by nothing — changing them has no effect on this alert or on retrieval.

Check in this order: prompt version changed → evidence block truncated by
`RAG_CONTEXT_BUDGET_TOKENS` (claims cut off mid-ID) → retrieval returning stale
or re-embedded claim IDs after a Qdrant restore. This alert is about product
integrity, not uptime: an answer citing an unreachable claim is exactly the
failure the whole provenance design exists to prevent.

---

## 11. Worker metrics (why some panels are quiet)

`api/app/metrics.py` registers every metric in the **API process**. Only three of its
`record_*` helpers have a caller: `record_http_request` (middleware) and
`record_rag_query` / `record_unverified_citations` (`services/rag.py`).

`record_claims`, `record_contradictions`, `record_llm_tokens`, `record_llm_cost`,
`record_rabbit_hole` and `set_rabbit_holes_by_status` are **never called**, in the API
or in the workers — `grep -rn "record_claims\|record_llm_cost\|set_rabbit_holes_by_status"
--include=*.py api workers packages` returns only their definitions. So the Pipeline
and LLM rows of the dashboard are empty because nothing produces those series, not
merely because the work happens in another process.

Three ways to close the gap, in order of preference:

1. **celery-exporter** (`danihodovic/celery-exporter`) for queue depth and task
   counters, plus the Redis broker. Uncomment the `celery` job in
   `prometheus.yml`. This is what `WorkerQueueBacklog` expects.
2. **A tiny metrics sidecar in the worker image**: run
   `prometheus_client.start_http_server(9100)` in the worker's
   `worker_ready` signal and add a scrape job. Counters are then per worker
   process, so aggregate with `sum(...)` — which the dashboard queries already do.
3. **Derive from Postgres** for spend and claims (the `billing_usage` and `jobs`
   tables are authoritative), via a small exporter or a cron job that pushes to
   a Prometheus textfile.

Until one of these exists, treat those panels as "API-side only" and read
`billing_usage` / `jobs` for ground truth.

---

## 12. Smoke test fails

`scripts/smoke.sh` runs four checks: `GET /health` returns 200, the health payload
reports a boolean `neo4j`, `GET /api/v1/rabbitholes` answers 200/401 (never 5xx), and
`GET /metrics` returns 200 with an `http_requests_total` series. Each failure points at
one thing.

| Symptom | Meaning | First command |
|---|---|---|
| `GET /health returned 000` | Nothing listening / DNS wrong | `dc ps api` |
| `GET /health returned 502` | Proxy up, API down | `dc logs --tail=100 api` |
| `health status is 'degraded'` | API up, a required subsystem is up and an optional one is not | `curl -sS localhost:8000/health \| python3 -m json.tool` |
| `health status is 'error'` | Postgres or Neo4j is down (HTTP 503) | `dc ps postgres neo4j` |
| `health payload has no boolean 'neo4j' field` | **Expected today** — see the warning below | — |
| `/api/v1/rabbitholes returned 500` | Route exists, its dependencies do not | `dc logs --tail=200 api \| grep Traceback` |
| `/api/v1/rabbitholes returned 403` | Token lacks scope (warn, not fail) | check the Clerk role claims |
| `/metrics returned 404` | `setup_metrics(app)` not called, or an old image | `dc exec api python -c "import app.metrics as m; print(m.metrics_enabled())"` |
| `/metrics` has no `http_requests_total` | Something else is serving that path | `dc exec api curl -fsS localhost:8000/metrics \| head` |
| `environment is 'development'` | The prod override was not applied (only checked with `RHM_SMOKE_EXPECT_PROD=1`) | `dc config \| grep ENVIRONMENT` |

**Warning: check 2 cannot pass against this API.** The script parses a top-level
`"neo4j"` boolean and an `"auth"` string from `/health`; `app/main.py` returns
`checks.neo4j.ok` and publishes no auth mode at all (audit C4 removed it so an
anonymous caller cannot learn which auth mode is active). The result is a guaranteed
`health payload has no boolean 'neo4j' field` failure and a `dev-bypass` warning that
never fires. Fix the script — do not re-add the fields.

Exit codes: `0` all good, `1` at least one check failed, `2` usage error. It is
safe to run repeatedly — every request is a GET.

---

## 13. Known gaps (read before trusting a green dashboard)

* **No exporter for Postgres, Neo4j, Qdrant, node or Celery is deployed by
  default.** The scrape jobs are commented in `prometheus.yml`, so
  `Neo4jDown`, `PostgresDown`, `QdrantDown`, `DiskSpaceLow` and
  `WorkerQueueBacklog` cannot fire even if you uncomment their rules. Until then,
  `scripts/smoke.sh` plus the `/health` `checks.neo4j.ok` flag are the real
  availability signal.
* **Nine further alert rules are disabled** — `WorkerQueueBacklog`,
  `WorkerQueueBacklogCritical`, `RabbitHoleFailureRateHigh`, `Neo4jDown`,
  `PostgresDown`, `QdrantDown`, `DiskSpaceLow`, `DiskSpaceCritical`,
  `LlmSpendHigh`, `LlmSpendCritical` sit commented in
  `infra/prometheus/alerts.todo.yml` (§10). Only `ApiDown`,
  `ApiHighErrorRate`, `ApiLatencyP99High` and
  `CitationVerificationFailureRateHigh` are loaded.
* **Half the dashboard has no producer** (§11): `claims_total`,
  `contradictions_total`, `llm_tokens_total`, `llm_cost_usd_total` and
  `rabbit_holes_total` are registered but never incremented.
* **`scripts/smoke.sh` cannot pass check 2** (§12): it reads `/health` fields the API
  no longer returns.
* **`/metrics` is unauthenticated.** It is loopback-bound in compose and
  private-network-only on Fly; do not publish it.
* **Multiple uvicorn workers split the Prometheus registry.** Keep
  `API_WORKERS=1` per container (the prod compose default) and scale with replicas.
* **No alert for `web` (frontend) availability** — it has no metrics endpoint.
  Probe it from outside (`blackbox_exporter` + `probe_success`) if you need one.
* **The API and the web container are published on all interfaces.**
  `docker-compose.prod.yml` does not reset the base file's `8000:8000` and
  `3000:80` mappings — only the datastores are bound to `127.0.0.1`. Add
  `ports: !reset []` (Compose ≥ 2.24) to `api` and `web`, or put a proxy in front,
  before exposing the host.
* **Backups are not scheduled.** Add a cron/systemd timer:
  `15 3 * * * cd /srv/rhm && ./scripts/backup.sh --keep 14 --out /mnt/backups`.
