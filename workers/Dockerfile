# syntax=docker/dockerfile:1
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

FROM base AS builder
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential libpq-dev \
    && rm -rf /var/lib/apt/lists/*
COPY workers/requirements.txt /tmp/requirements.txt
RUN python -m venv /opt/venv && \
    /opt/venv/bin/pip install --upgrade pip && \
    /opt/venv/bin/pip install -r /tmp/requirements.txt

COPY packages/shared-types /packages/shared-types
COPY packages/llm-client /packages/llm-client
COPY packages/llm-prompts /packages/llm-prompts
RUN /opt/venv/bin/pip install --no-deps \
        /packages/shared-types /packages/llm-client /packages/llm-prompts

FROM base AS runtime
# Playwright's browser deps are only needed for the JS-heavy-page fallback.
RUN apt-get update && apt-get install -y --no-install-recommends \
        libpq5 curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 appuser

COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# Chromium is installed as root, then the tree is handed to the runtime user.
RUN playwright install --with-deps chromium 2>/dev/null || \
    echo "playwright browser install skipped"

COPY --chown=appuser:appuser workers /app

USER appuser

HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
    CMD celery -A workers.celery_app inspect ping -d celery@$HOSTNAME || exit 1

CMD ["celery", "-A", "workers.celery_app", "worker", "-Q", "crawl", "-c", "4", "--loglevel=info"]
