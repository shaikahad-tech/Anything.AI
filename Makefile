# Rabbit Hole Mapper — developer entry points.
#
# Everything here is meant to be run from the repository root:
#   make install   ·  make up  ·  make test  ·  make lint  ·  make api
#
# Override the interpreter with `make PYTHON=.venv/bin/python <target>`.
#
# ── Tool pins and commands are shared with CI ────────────────────────────────
# .github/workflows/ci.yml installs the SAME versions and runs the SAME commands
# as the lint / typecheck / test targets below. If you change a pin or a command
# here, change it there in the same commit (M7 pin drift). The pins are exact
# (==) on purpose: a floating ruff or mypy turns a green branch red overnight.

SHELL := /bin/bash
.DEFAULT_GOAL := help

PYTHON ?= python3
RUFF ?= $(PYTHON) -m ruff
MYPY ?= $(PYTHON) -m mypy

# --- Shared with .github/workflows/ci.yml (keep byte-identical) --------------
RUFF_VERSION          := 0.17.8
MYPY_VERSION          := 2.5.0
PYTEST_VERSION        := 8.3.4
PYTEST_ASYNCIO_VERSION := 0.25.0
PYTEST_ENV_VERSION    := 1.1.5

# --- The commands themselves. CI runs these verbatim. ------------------------
LINT_PATHS     := api workers packages tests eval
LINT_CMD       := $(RUFF) check $(LINT_PATHS)
FORMAT_CMD     := $(RUFF) format --check $(LINT_PATHS)
MYPY_CMD       := $(MYPY) packages/ api/app --ignore-missing-imports
TEST_PATHS     := tests/ eval/tests
PYTEST_CMD     := $(PYTHON) -m pytest $(TEST_PATHS) -q

COMPOSE_FILE := infra/docker/docker-compose.yml
COMPOSE := docker compose -f $(COMPOSE_FILE) --env-file .env

PACKAGES := packages/shared-types packages/llm-client packages/llm-prompts
EDITABLES := -e packages/shared-types -e packages/llm-client -e packages/llm-prompts

.PHONY: help env-file install up down logs migrate seed-schema test lint fmt \
        typecheck api web clean

help: ## Show this help
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

# .env is git-ignored, so a fresh clone does not have one. `make up` creates it
# from .env.example; the compose file marks env_file as `required: false` so a
# bare `docker compose up -d` also works (M5). Every target that reads it
# depends on this.
env-file:
	@test -f .env || { echo "→ no .env found, creating one from .env.example"; cp .env.example .env; }

install: ## Install API + worker dependencies, the three local packages, and dev tools
	$(PYTHON) -m pip install --upgrade pip
	$(PYTHON) -m pip install -r api/requirements.txt
	$(PYTHON) -m pip install -r workers/requirements.txt
	$(PYTHON) -m pip install $(EDITABLES)
	$(PYTHON) -m pip install \
		"pytest==$(PYTEST_VERSION)" \
		"pytest-asyncio==$(PYTEST_ASYNCIO_VERSION)" \
		"pytest-env==$(PYTEST_ENV_VERSION)" \
		"ruff==$(RUFF_VERSION)" \
		"mypy==$(MYPY_VERSION)"

up: env-file ## Start the whole stack (postgres, neo4j, redis, qdrant, minio, api, workers)
	$(COMPOSE) up -d --build
	@echo "→ API   http://localhost:8000/health"
	@echo "→ Neo4j http://localhost:7474  (neo4j / rabbitholepass)"
	@echo "→ MinIO http://localhost:9001  (minioadmin / minioadmin)"

down: env-file ## Stop the stack (volumes are kept)
	$(COMPOSE) down

logs: env-file ## Tail stack logs (make logs SERVICE=api for one service)
	$(COMPOSE) logs -f --tail=100 $(SERVICE)

# `$(PYTHON) -m alembic` rather than a bare `alembic`: every other target runs
# the interpreter, so the CLI is the one in the same environment the app runs in
# (M8). A bare `alembic` picks up whatever is first on PATH — on a box with a
# system alembic that is the wrong venv, or nothing at all.
migrate: env-file ## Apply Postgres migrations (alembic upgrade head)
	@set -a; [ -f .env ] && . ./.env; set +a; \
	cd api && $(PYTHON) -m alembic upgrade head

seed-schema: ## Create Neo4j constraints and full-text indexes
	@set -a; [ -f .env ] && . ./.env; set +a; \
	$(PYTHON) packages/graph-schema/init_schema.py

test: ## Run the test suite (tests/ + eval/tests, no external services needed)
	$(PYTEST_CMD)

lint: ## Lint with ruff (exactly what CI's lint job runs)
	$(LINT_CMD)
	$(FORMAT_CMD)

fmt: ## Reformat everything with ruff, then auto-fix the fixable lint findings
	$(RUFF) format $(LINT_PATHS)
	$(RUFF) check --fix $(LINT_PATHS)

typecheck: ## Type-check the local packages and the API (exactly what CI runs)
	$(MYPY_CMD)

api: ## Run the API with autoreload on :8000
	cd api && PYTHONPATH=".:../packages/shared-types:../packages/llm-client:../packages/llm-prompts" \
		$(PYTHON) -m uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

web: ## Run the Vite dev server on :3000
	@test -f web/package.json || { \
		echo "web/package.json not found — the React app is not in this snapshot yet."; \
		echo "web/Dockerfile and web/nginx.conf are ready for it."; exit 1; }
	@if [ -f web/package-lock.json ]; then cd web && npm ci; else cd web && npm install; fi
	cd web && npm run dev -- --host 0.0.0.0 --port 3000

clean: ## Remove caches, build artefacts and bytecode
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	find . -type f -name '*.py[co]' -delete
	rm -rf .pytest_cache .ruff_cache .mypy_cache build dist
	rm -rf packages/*/*.egg-info packages/*/build api/build workers/build
	@echo "→ clean"
