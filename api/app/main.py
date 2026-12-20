"""
Rabbit Hole Mapper — API Gateway.

Changes over the original:

* A real lifespan: connectivity is probed at startup, failures are logged rather
  than fatal, and the Neo4j driver is closed on shutdown (it never was).
* ``/health`` reports which subsystems are reachable and which LLM provider was
  resolved, so a misconfigured deployment is obvious immediately.
* Consistent JSON error envelope for unhandled exceptions, instead of a bare 500.
* The Qdrant collection is bootstrapped at the configured embedding dimension.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import sentry_sdk
import structlog
from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from neo4j.exceptions import ServiceUnavailable
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
from sqlalchemy.exc import InterfaceError, OperationalError

from app.config import settings
from app.db.neo4j_client import close_driver, verify_connectivity
from app.metrics import setup_metrics
from app.routers import chat, export, narrator, rabbitholes, sources, ws
from app.services.retrieval import QdrantRestStore
from app.telemetry import setup_telemetry
from rhm_llm_client import LLMError, describe, embedding_dimension

log = structlog.get_logger(__name__)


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
    async def health() -> dict[str, object]:
        llm = describe()
        return {
            "status": "ok",
            "service": "rhm-api",
            "version": "0.2.0",
            "environment": settings.ENVIRONMENT,
            "auth": "dev-bypass" if settings.dev_auth_bypass else "clerk",
            "neo4j": await verify_connectivity(),
            "llm": llm,
        }

    return app


app = create_app()
