"""
Rabbit Hole Mapper — API Gateway.

Changes over the original:

* A real lifespan: connectivity is probed at startup, failures are logged rather
  than fatal, and the Neo4j driver is closed on shutdown (it never was).
* ``/health`` reports which subsystems are reachable and which LLM provider was
  resolved, so a misconfigured deployment is obvious immediately.
* ``/health`` derives its status from live probes (audit C4). It used to return a
  literal ``"status": "ok"`` while Neo4j was down, and the Docker/Fly/compose
  healthchecks trusted it, so a broken deployment looked healthy and stayed in
  rotation. Required subsystems (Postgres, Neo4j) failing now yields ``error``
  with HTTP 503; optional ones (Redis, Qdrant, LLM) failing yields ``degraded``
  with HTTP 200, so a transient blip does not pull machines out of rotation.
* Consistent JSON error envelope for unhandled exceptions, instead of a bare 500.
* The Qdrant collection is bootstrapped at the configured embedding dimension.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import sentry_sdk
import structlog
from fastapi import FastAPI, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from neo4j.exceptions import ServiceUnavailable
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
from sqlalchemy import text
from sqlalchemy.exc import InterfaceError, OperationalError

from app.config import settings
from app.db.neo4j_client import close_driver, verify_connectivity
from app.db.postgres import engine
from app.metrics import setup_metrics
from app.pubsub import get_redis
from app.routers import chat, export, narrator, rabbitholes, sources, ws
from app.services.retrieval import QdrantRestStore
from app.telemetry import setup_telemetry
from rhm_llm_client import LLMError, describe, embedding_dimension

log = structlog.get_logger(__name__)

# What /health treats as required vs optional (audit C4).
#
# required — the API cannot serve a single useful request without it, so its loss
#            is an outage: status "error" and HTTP 503.
# optional — losing it degrades features (rate limiting, chat, semantic search)
#            but the API still answers; status "degraded" and HTTP 200, so a
#            transient blip never pulls a healthy machine out of rotation.
REQUIRED_SUBSYSTEMS: tuple[str, ...] = ("postgres", "neo4j")
OPTIONAL_SUBSYSTEMS: tuple[str, ...] = ("redis", "qdrant", "llm")

# Each probe is bounded: a hung dependency must not hang the healthcheck (Docker
# would then kill and restart a container that is otherwise fine).
HEALTH_PROBE_TIMEOUT_SECONDS = 3.0


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    log.info("api.startup", environment=settings.ENVIRONMENT, debug=settings.DEBUG)

    if not await verify_connectivity():
        log.error("api.startup.neo4j_unreachable", uri=settings.NEO4J_URI)
    # Bootstrap the vector collection at exactly the dimension the embedder
    # produces. If these disagree, every upsert fails — so we assert it here.
    try:
        dimension = embedding_dimension()
        store = QdrantRestStore(settings.QDRANT_URL, settings.QDRANT_API_KEY)
        await store.ensure_collection(dimension)
        log.info("api.startup.qdrant_ready", dimension=dimension)
    except LLMError as exc:
        log.error("api.startup.embedding_unconfigured", error=str(exc))
    except Exception as exc:
        log.warning("api.startup.qdrant_unavailable", error=str(exc))

    llm = describe()
    log.info("api.startup.llm", **llm)
    if str(llm.get("chat_provider", "")).startswith("unconfigured"):
        log.warning("api.startup.no_llm", detail=llm.get("chat_provider"))

    try:
        yield
    finally:
        await close_driver()
        log.info("api.shutdown")


def create_app() -> FastAPI:
    if settings.SENTRY_DSN:
        sentry_sdk.init(
            dsn=settings.SENTRY_DSN,
            environment=settings.ENVIRONMENT,
            integrations=[StarletteIntegration(), FastApiIntegration()],
            traces_sample_rate=0.1,
        )

    app = FastAPI(
        title="Rabbit Hole Mapper API",
        version="0.2.0",
        description=(
            "Research intelligence platform — knowledge graph, contradiction engine, "
            "and graph-grounded retrieval."
        ),
        docs_url="/docs" if settings.DEBUG else None,
        redoc_url="/redoc" if settings.DEBUG else None,
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    setup_telemetry(app)

    app.include_router(rabbitholes.router, prefix="/api/v1")
    app.include_router(sources.router, prefix="/api/v1")
    app.include_router(chat.router, prefix="/api/v1")
    app.include_router(export.router, prefix="/api/v1")
    app.include_router(narrator.router, prefix="/api/v1")
    app.include_router(ws.router)

    # After the routers, so route templates resolve for the request histogram.
    setup_metrics(app)

    @app.exception_handler(OperationalError)
    @app.exception_handler(InterfaceError)
    async def _db_unavailable(request: Request, exc: Exception) -> JSONResponse:
        """
        A missing or unreachable database is an outage, not a bug. Returning 500
        for it hides the cause from the operator and the client; 503 plus the
        subsystem name is actionable.
        """
        log.error("api.database_unavailable", path=request.url.path, error=str(exc))
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "detail": "The database is unavailable. Is Postgres running and "
                "is DATABASE_URL correct?"
            },
        )

    @app.exception_handler(ConnectionError)
    async def _backend_unreachable(request: Request, exc: Exception) -> JSONResponse:
        """
        A refused socket to a datastore surfaces as ConnectionRefusedError (an
        OSError subclass) rather than as a driver-specific exception, so it has
        to be caught explicitly or the client sees an opaque 500.
        """
        log.error("api.backend_unreachable", path=request.url.path, error=str(exc))
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "detail": "A backend service is unreachable (database, graph, or "
                "vector store). Check that the datastores are running."
            },
        )

    @app.exception_handler(ServiceUnavailable)
    async def _graph_unavailable(request: Request, exc: Exception) -> JSONResponse:
        log.error("api.graph_unavailable", path=request.url.path, error=str(exc))
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "detail": "The graph database is unavailable. Is Neo4j running and "
                "is NEO4J_URI correct?"
            },
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        log.exception("api.unhandled", path=request.url.path)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": "Internal server error"},
        )

    @app.get("/health", tags=["meta"])
    async def health(response: Response) -> dict[str, Any]:
        """
        Liveness/readiness for the Docker, compose and Fly healthchecks.

        Unauthenticated on purpose: an orchestrator cannot present a token. It
        therefore reports subsystem *reachability* only, and deliberately says
        nothing about which authentication mode is active (audit C4 — the old
        ``"auth": "dev-bypass"`` field told an anonymous caller that every
        request was being accepted as one synthetic user).

        Status derivation:

        * ``error``    — a required subsystem is down. HTTP 503.
        * ``degraded`` — required subsystems are up, at least one optional one is
          not. HTTP 200, so a transient dependency blip keeps the machine in
          rotation.
        * ``ok``       — everything responds. HTTP 200.
        """
        probes = await asyncio.gather(
            _probe_postgres(),
            _probe_neo4j(),
            _probe_redis(),
            _probe_qdrant(),
            _probe_llm(),
        )
        checks = dict(zip(REQUIRED_SUBSYSTEMS + OPTIONAL_SUBSYSTEMS, probes, strict=True))

        required_down = [name for name in REQUIRED_SUBSYSTEMS if not checks[name]["ok"]]
        optional_down = [name for name in OPTIONAL_SUBSYSTEMS if not checks[name]["ok"]]

        if required_down:
            overall = "error"
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
            log.error("api.health.error", down=required_down, optional_down=optional_down)
        elif optional_down:
            overall = "degraded"
            response.status_code = status.HTTP_200_OK
            log.warning("api.health.degraded", down=optional_down)
        else:
            overall = "ok"
            response.status_code = status.HTTP_200_OK

        return {
            "status": overall,
            "service": "rhm-api",
            "version": "0.2.0",
            "environment": settings.ENVIRONMENT,
            # Documented contract: which failures are outages and which are not.
            "required": list(REQUIRED_SUBSYSTEMS),
            "optional": list(OPTIONAL_SUBSYSTEMS),
            "checks": checks,
            "llm": checks["llm"].get("detail") or {},
        }

    return app


app = create_app()


# ---------------------------------------------------------------------------
# Health probes (audit C4)
# ---------------------------------------------------------------------------


def _check(
    ok: bool, *, required: bool, error: str | None = None, detail: Any = None
) -> dict[str, Any]:
    return {"ok": ok, "required": required, "error": error, "detail": detail}


async def _probe_postgres() -> dict[str, Any]:
    """Required. A trivial round trip; the pool is pinged on checkout."""

    async def _run() -> None:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    try:
        await asyncio.wait_for(_run(), timeout=HEALTH_PROBE_TIMEOUT_SECONDS)
    except Exception as exc:
        return _check(False, required=True, error=f"{exc.__class__.__name__}: {exc}")
    return _check(True, required=True)


async def _probe_neo4j() -> dict[str, Any]:
    """Required. The graph is the product, not an accessory."""

    try:
        # Resolved through this module's namespace so tests and operators can
        # patch ``app.main.verify_connectivity`` to force the down path.
        ok = await asyncio.wait_for(verify_connectivity(), timeout=HEALTH_PROBE_TIMEOUT_SECONDS)
    except Exception as exc:
        return _check(False, required=True, error=f"{exc.__class__.__name__}: {exc}")
    if not ok:
        return _check(False, required=True, error="neo4j: verify_connectivity failed")
    return _check(True, required=True)


async def _probe_redis() -> dict[str, Any]:
    """Optional: rate limiting and WebSocket fanout degrade without it."""

    try:
        await asyncio.wait_for(get_redis().ping(), timeout=HEALTH_PROBE_TIMEOUT_SECONDS)
    except Exception as exc:
        return _check(False, required=False, error=f"{exc.__class__.__name__}: {exc}")
    return _check(True, required=False)


async def _probe_qdrant() -> dict[str, Any]:
    """Optional: semantic search degrades to the lexical arm without it."""

    headers = {"api-key": settings.QDRANT_API_KEY} if settings.QDRANT_API_KEY else {}
    try:
        async with httpx.AsyncClient(timeout=HEALTH_PROBE_TIMEOUT_SECONDS) as client:
            resp = await client.get(
                f"{settings.QDRANT_URL.rstrip('/')}/collections", headers=headers
            )
        if resp.status_code >= 500:
            return _check(False, required=False, error=f"qdrant: HTTP {resp.status_code}")
        if resp.status_code == 401:  # wrong/missing API key
            return _check(False, required=False, error="qdrant: HTTP 401 (check QDRANT_API_KEY)")
    except Exception as exc:
        return _check(False, required=False, error=f"{exc.__class__.__name__}: {exc}")
    return _check(True, required=False)


async def _probe_llm() -> dict[str, Any]:
    """Optional: chat and extraction need it, the rest of the API does not."""

    try:
        detail = describe()
    except Exception as exc:
        return _check(False, required=False, error=f"{exc.__class__.__name__}: {exc}")
    provider = str(detail.get("chat_provider", ""))
    if provider.startswith("unconfigured"):
        return _check(
            False, required=False, error="llm: no chat provider configured", detail=detail
        )
    return _check(True, required=False, detail=detail)
