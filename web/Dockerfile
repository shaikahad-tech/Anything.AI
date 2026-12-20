# syntax=docker/dockerfile:1
#
# Rabbit Hole Mapper — web (Vite SPA) production image.
#
# Build from the web/ directory (this is what infra/docker/docker-compose.yml does:
#   context: ../../web  ·  dockerfile: Dockerfile):
#
#   docker build -t rhm-web --build-arg VITE_API_BASE=https://api.example.com web/
#
# NOTE: Vite inlines env vars at BUILD time. Setting VITE_API_BASE as a runtime
# `environment:` entry on the container has no effect on the bundle — pass it as
# a build arg instead. Add a web/.dockerignore containing `node_modules` and
# `dist` so the COPY below stays small.

# ─── Stage 1: build the static bundle ────────────────────────────────────────
FROM node:20-alpine AS build

WORKDIR /app

ENV CI=true \
    NPM_CONFIG_FUND=false \
    NPM_CONFIG_AUDIT=false

# Manifests first so the dependency layer caches across source changes.
COPY package.json package-lock.json* npm-shrinkwrap.json* ./

# Reproducible when a lockfile is committed, best-effort otherwise.
RUN if [ -f package-lock.json ] || [ -f npm-shrinkwrap.json ]; then \
        npm ci; \
    else \
        npm install; \
    fi

COPY . .

ARG VITE_API_BASE=http://localhost:8000
ENV VITE_API_BASE=${VITE_API_BASE}

RUN npm run build

# Fail the build loudly if the SPA entrypoint was not produced.
RUN test -f dist/index.html || (echo "ERROR: dist/index.html missing — check the build script" >&2 && exit 1)

# ─── Stage 2: serve it ───────────────────────────────────────────────────────
FROM nginx:alpine AS runtime

# Installed as a conf.d drop-in, so it must be a `server { }` block, not a full
# nginx.conf (see nginx.conf header).
COPY nginx.conf /etc/nginx/conf.d/default.conf

COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 80

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD wget -qO- http://localhost/healthz >/dev/null 2>&1 || exit 1

CMD ["nginx", "-g", "daemon off;"]
