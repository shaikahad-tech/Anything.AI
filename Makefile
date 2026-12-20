# Rabbit Hole Mapper — developer entry points.
#
# Everything here is meant to be run from the repository root:
#   make install   ·  make up  ·  make test  ·  make lint  ·  make api
#
# Override the interpreter with `make PYTHON=.venv/bin/python <target>`.

SHELL := /bin/bash
.DEFAULT_GOAL := help

PYTHON ?= python3
RUFF ?= $(PYTHON) -m ruff
MYPY ?= $(PYTHON) -m mypy

COMPOSE_FILE := infra/docker/docker-compose.yml
COMPOSE := docker compose -f $(COMPOSE_FILE) --env-file .env

LINE_LENGTH := 100
PY_SRC := api workers packages tests
PACKAGES := packages/shared-types packages/llm-client packages/llm-prompts
EDITABLES := -e packages/shared-types -e packages/llm-client -e packages/llm-prompts

# Same carve-outs as CI (see README → Known issues).
RUFF_IGNORE := E501,F401,F821
MYPY_FLAGS := --ignore-missing-imports --exclude 'services/export\.py' --disable-error-code=assignment

.PHONY: help install up down logs migrate seed-schema test lint fmt typecheck api web clean

help: ## Show this help
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

install: ## Install API + worker dependencies, the three local packages, and dev tools
	$(PYTHON) -m pip install --upgrade pip
	$(PYTHON) -m pip install -r api/requirements.txt
	$(PYTHON) -m pip install -r workers/requirements.txt
	$(PYTHON) -m pip install $(EDITABLES)
	$(PYTHON) -m pip install "pytest==8.3.4" "pytest-asyncio==0.24.0" "pytest-env==1.1.5" \
		"ruff==0.17.8" "mypy==2.5.0"

up: ## Start the whole stack (postgres, neo4j, redis, qdrant, minio, api, workers)
	@test -f .env || { echo "→ no .env found, creating one from .env.example"; cp .env.example .env; }
	$(COMPOSE) up -d --build
	@echo "→ API   http://localhost:8000/health"
	@echo "→ Neo4j http://localhost:7474  (neo4j / rabbitholepass)"
	@echo "→ MinIO http://localhost:9001  (minioadmin / minioadmin)"

down: ## Stop the stack (volumes are kept)
	$(COMPOSE) down

logs: ## Tail stack logs (make logs SERVICE=api for one service)
	$(COMPOSE) logs -f --tail=100 $(SERVICE)

migrate: ## Apply Postgres migrations (alembic upgrade head)
	@set -a; [ -f .env ] && . ./.env; set +a; \
	cd api && alembic upgrade head

seed-schema: ## Create Neo4j constraints and full-text indexes
	@set -a; [ -f .env ] && . ./.env; set +a; \
	$(PYTHON) packages/graph-schema/init_schema.py

test: ## Run the test suite (no external services needed)
	$(PYTHON) -m pytest tests/ -q

lint: ## Lint with ruff (same rules as CI)
	$(RUFF) check --line-length $(LINE_LENGTH) --select E,F --ignore $(RUFF_IGNORE) $(PY_SRC)

fmt: ## Reformat everything with ruff, then auto-fix the fixable lint findings
	$(RUFF) format --line-length $(LINE_LENGTH) $(PY_SRC)
	$(RUFF) check --fix --line-length $(LINE_LENGTH) --select E,F --ignore $(RUFF_IGNORE) $(PY_SRC)

typecheck: ## Type-check the local packages and the API
	PYTHONPATH=api:packages/shared-types:packages/llm-client:packages/llm-prompts \
		$(MYPY) $(MYPY_FLAGS) $(PACKAGES) api/app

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
