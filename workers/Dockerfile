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
# --no-deps is safe ONLY because workers/requirements.txt now lists everything
# these three packages import at runtime — including pydantic and
# pydantic-settings, which used to be missing and killed the worker on boot
# (B1). Anything rhm_shared_types starts importing must be added there.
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

# ── Chromium for the crawler's JS fallback (M16) ─────────────────────────────
# A failed install FAILS THE BUILD. It used to be
#
#     RUN playwright install --with-deps chromium 2>/dev/null || \
#         echo "playwright browser install skipped"
#
# which threw away the error, exited 0, and shipped an image that advertises a
# JS fallback it does not have. workers/workers/tasks/crawl_article.py imports
# playwright.async_api lazily and has no availability check, so the missing
# browser only surfaced mid-crawl as an opaque launch error on the one class of
# page trafilatura cannot render.
#
# Why fail rather than degrade: the crawler code is owned by another team and
# contains no "playwright unavailable, JS fallback disabled" path to switch on,
# so a degraded image would be a silent one. Failing loudly at build time is the
# only option that keeps the image's capabilities honest, and it makes a flaky
# download a visible, retryable build failure instead of a latent data gap.
# (`--with-deps` needs root, which is why this runs before USER appuser.)
RUN playwright install --with-deps chromium

# Prove the browser is actually on disk. `playwright install` can exit 0 without
# a usable tree (a stale marker in PLAYWRIGHT_BROWSERS_PATH, an interrupted
# download), so check for the executable itself rather than trusting the exit
# code. If this fails the build fails — by design.
RUN set -eu; \
    for exe in "${PLAYWRIGHT_BROWSERS_PATH}"/chromium-*/chrome-linux/chrome; do \
        [ -x "$exe" ] && echo "chromium present: $exe" && exit 0; \
    done; \
    echo "ERROR: playwright chromium is not installed under ${PLAYWRIGHT_BROWSERS_PATH}." >&2; \
    echo "The crawler's JS fallback cannot work; refusing to build this image." >&2; \
    exit 1

COPY --chown=appuser:appuser workers /app

USER appuser

HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
    CMD celery -A workers.celery_app inspect ping -d celery@$HOSTNAME || exit 1

CMD ["celery", "-A", "workers.celery_app", "worker", "-Q", "crawl", "-c", "4", "--loglevel=info"]
