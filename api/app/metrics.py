"""
Prometheus instrumentation for the Rabbit Hole Mapper API.

Design constraints this module is built around:

* **Import-safe.** Importing this module creates metric objects and nothing
  else: no network calls, no threads, no config reads. ``main.py`` (owned by
  the API team) imports ``setup_metrics`` and calls it once inside
  ``create_app()``.
* **Degrades to no-ops.** ``prometheus_client`` is an optional dependency. If it
  is missing the module still imports, ``setup_metrics`` is a no-op, and every
  ``record_*`` helper silently does nothing. Nothing in the request path can
  raise because metrics are unavailable.
* **No direct prometheus_client imports at call sites.** Application code and
  workers call the ``record_*`` helpers below, so a later swap of the metrics
  library touches exactly one file.

Metric catalogue (see ``deploy/RUNBOOK.md`` § 9 "Reading the dashboards" for how they are used):

  http_requests_total{method,route,status}              counter
  http_request_duration_seconds{method,route,status}    histogram
  rabbit_holes_total{status}                            gauge
  claims_total                                          counter
  contradictions_total                                  counter
  llm_tokens_total{provider,model,kind}                 counter
  llm_cost_usd_total{provider,model}                    counter
  rag_queries_total{outcome}                            counter
  citation_unverified_total                             counter

``route`` is always the *route template* (``/api/v1/rabbitholes/{rabbit_hole_id}``),
never the concrete path, so cardinality stays bounded. Unmatched requests are
labelled ``unmatched``.

Wiring (for the owner of ``api/app/main.py``)::

    from app.metrics import setup_metrics
    ...
    app = FastAPI(...)
    setup_metrics(app)          # mount /metrics + install the timing middleware

Call it after the routers are included if you want route templates to resolve
for every request; either order works, but after ``include_router`` is best.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Final

log = logging.getLogger(__name__)

# The path the scraper hits. Also the path the middleware skips, so a scrape
# never measures itself.
METRICS_PATH: Final[str] = "/metrics"

# Outcomes the RAG service can report. Kept here so callers use a constant
# rather than a bare string, and so a typo shows up in one place.
RAG_ANSWERED: Final[str] = "answered"
RAG_NO_EVIDENCE: Final[str] = "no_evidence"
RAG_DEGRADED: Final[str] = "degraded"
RAG_OUTCOMES: Final[frozenset[str]] = frozenset({RAG_ANSWERED, RAG_NO_EVIDENCE, RAG_DEGRADED})

# Histogram buckets in seconds: 5 ms → 10 s. The upper buckets matter because
# /api/v1/rabbitholes/{id}/narrative and /chat block on an LLM round-trip.
_DURATION_BUCKETS: Final[tuple[float, ...]] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)

# ── Optional dependency ───────────────────────────────────────────────────────
# Broad except: a broken/partial install must not take the API down with it.
try:  # pragma: no cover - exercised by the "no prometheus_client" path
    from prometheus_client import (
        CONTENT_TYPE_LATEST,
        Counter,
        Gauge,
        Histogram,
        generate_latest,
        make_asgi_app,
    )

    PROMETHEUS_AVAILABLE = True
except Exception:
    CONTENT_TYPE_LATEST = "text/plain; version=0.0.4; charset=utf-8"  # type: ignore[assignment]
    Counter = Gauge = Histogram = None  # type: ignore[assignment,misc]
    generate_latest = make_asgi_app = None  # type: ignore[assignment]
    PROMETHEUS_AVAILABLE = False

# Starlette is a hard dependency of FastAPI, but these are imported at module
# level on purpose: ``from __future__ import annotations`` makes every
# annotation a string, and FastAPI resolves those strings against *module*
# globals. A function-local import would leave ``Request`` unresolved and
# FastAPI would silently treat the parameter as a required query parameter.
try:  # pragma: no cover
    from starlette.requests import Request
    from starlette.responses import Response
except Exception:
    Request = Response = None  # type: ignore[assignment,misc]


def metrics_enabled() -> bool:
    """True when prometheus_client is importable and metrics are registered."""
    return PROMETHEUS_AVAILABLE


# ── Metric objects ────────────────────────────────────────────────────────────
# ``None`` when prometheus_client is absent; every helper below guards on that.

HTTP_REQUESTS: Any = None
HTTP_DURATION: Any = None
RABBIT_HOLES: Any = None
CLAIMS: Any = None
CONTRADICTIONS: Any = None
LLM_TOKENS: Any = None
LLM_COST: Any = None
RAG_QUERIES: Any = None
CITATION_UNVERIFIED: Any = None

if PROMETHEUS_AVAILABLE:
    HTTP_REQUESTS = Counter(
        "http_requests_total",
        "HTTP requests handled by the API, by method, route template and status code.",
        ["method", "route", "status"],
    )
    HTTP_DURATION = Histogram(
        "http_request_duration_seconds",
        "HTTP request latency in seconds, by method, route template and status code.",
        ["method", "route", "status"],
        buckets=_DURATION_BUCKETS,
    )
    RABBIT_HOLES = Gauge(
        "rabbit_holes_total",
        "Rabbit holes known to the API, by status (pending/running/completed/failed).",
        ["status"],
    )
    CLAIMS = Counter(
        "claims_total",
        "Claims ingested into the knowledge graph since process start.",
    )
    CONTRADICTIONS = Counter(
        "contradictions_total",
        "CONTRADICTS edges written by the contradiction engine since process start.",
    )
    LLM_TOKENS = Counter(
        "llm_tokens_total",
        "LLM tokens consumed, by provider, model and kind (prompt/completion).",
        ["provider", "model", "kind"],
    )
    LLM_COST = Counter(
        "llm_cost_usd_total",
        "Cumulative estimated LLM spend in USD, by provider and model.",
        ["provider", "model"],
    )
    RAG_QUERIES = Counter(
        "rag_queries_total",
        "RAG chat queries, by outcome (answered/no_evidence/degraded).",
        ["outcome"],
    )
    CITATION_UNVERIFIED = Counter(
        "citation_unverified_total",
        "Citations emitted by the LLM that could not be matched to a retrieved claim.",
    )


# ── record_* helpers ─────────────────────────────────────────────────────────
# These are the only metric API the rest of the codebase should touch. Each is
# cheap, never raises, and is a no-op when prometheus_client is unavailable.


def record_http_request(
    method: str,
    route: str,
    status: int,
    duration_seconds: float,
) -> None:
    """Record one HTTP request. The middleware calls this; manual call sites rarely need to."""
    if HTTP_REQUESTS is None or HTTP_DURATION is None:
        return
    try:
        labels = (method.upper(), route or "unmatched", str(status))
        HTTP_REQUESTS.labels(*labels).inc()
        HTTP_DURATION.labels(*labels).observe(max(duration_seconds, 0.0))
    except Exception:
        log.debug("metrics.record_http_failed", exc_info=True)


def record_rabbit_hole(status: str, count: int | None = None) -> None:
    """
    Track rabbit holes by status.

    With ``count`` the gauge for ``status`` is *set* (use this when you have a
    fresh ``SELECT status, count(*)``); without it the gauge is incremented by
    one (use this on creation).
    """
    if RABBIT_HOLES is None:
        return
    try:
        gauge = RABBIT_HOLES.labels(str(status))
        if count is None:
            gauge.inc()
        else:
            gauge.set(float(count))
    except Exception:
        log.debug("metrics.record_rabbit_hole_failed", exc_info=True)


def set_rabbit_holes_by_status(counts: dict[str, int]) -> None:
    """
    Replace the per-status gauge from a ``{status: count}`` mapping.

    Statuses absent from the mapping are reset to zero, so the gauge does not
    keep reporting a status that no longer exists.
    """
    if RABBIT_HOLES is None:
        return
    try:
        for status in ("pending", "running", "completed", "failed"):
            RABBIT_HOLES.labels(status).set(float(counts.get(status, 0)))
    except Exception:
        log.debug("metrics.set_rabbit_holes_failed", exc_info=True)


def record_claims(count: int = 1) -> None:
    """Count claims written to the graph (extraction worker, or API-side ingestion)."""
    if CLAIMS is None:
        return
    try:
        CLAIMS.inc(float(count))
    except Exception:
        log.debug("metrics.record_claims_failed", exc_info=True)


def record_contradictions(count: int = 1) -> None:
    """Count CONTRADICTS edges found by the contradiction engine."""
    if CONTRADICTIONS is None:
        return
    try:
        CONTRADICTIONS.inc(float(count))
    except Exception:
        log.debug("metrics.record_contradictions_failed", exc_info=True)


def record_llm_tokens(
    provider: str,
    model: str,
    kind: str,
    tokens: int,
) -> None:
    """
    Count LLM tokens.

    ``kind`` is ``"prompt"`` or ``"completion"`` (anything else is passed through
    as-is, so callers can add e.g. ``"cached"`` without changing this module).
    """
    if LLM_TOKENS is None or tokens <= 0:
        return
    try:
        LLM_TOKENS.labels(str(provider or "unknown"), str(model or "unknown"), str(kind)).inc(
            float(tokens)
        )
    except Exception:
        log.debug("metrics.record_llm_tokens_failed", exc_info=True)


def record_llm_cost(provider: str, model: str, cost_usd: float) -> None:
    """Add estimated spend for one LLM call. ``cost_usd`` comes from the client's own accounting."""
    if LLM_COST is None or not cost_usd or cost_usd < 0:
        return
    try:
        LLM_COST.labels(str(provider or "unknown"), str(model or "unknown")).inc(float(cost_usd))
    except Exception:
        log.debug("metrics.record_llm_cost_failed", exc_info=True)


def record_rag_query(outcome: str) -> None:
    """
    Record a RAG chat outcome.

    Use ``RAG_ANSWERED`` / ``RAG_NO_EVIDENCE`` / ``RAG_DEGRADED``. An unknown
    string is coerced to ``"degraded"`` so the label set stays bounded.
    """
    if RAG_QUERIES is None:
        return
    try:
        RAG_QUERIES.labels(outcome if outcome in RAG_OUTCOMES else RAG_DEGRADED).inc()
    except Exception:
        log.debug("metrics.record_rag_query_failed", exc_info=True)


def record_unverified_citations(count: int = 1) -> None:
    """Count citations the RAG verifier could not match to a retrieved claim."""
    if CITATION_UNVERIFIED is None or count <= 0:
        return
    try:
        CITATION_UNVERIFIED.inc(float(count))
    except Exception:
        log.debug("metrics.record_citations_failed", exc_info=True)


# ── ASGI plumbing ────────────────────────────────────────────────────────────


def _route_template(scope: dict[str, Any]) -> str:
    """
    Resolve the matched route template from the ASGI scope.

    Starlette puts the matched ``APIRoute`` on ``scope["route"]``; its ``.path``
    is the template with placeholders. Requests that matched nothing (404) get
    ``"unmatched"`` — never the raw URL, which would blow up cardinality.
    """
    route = scope.get("route")
    path = getattr(route, "path", None)
    if isinstance(path, str) and path:
        return path
    return "unmatched"


class PrometheusMiddleware:
    """
    Pure-ASGI timing middleware.

    Deliberately not ``BaseHTTPMiddleware``: that variant buffers the response
    and interacts badly with streaming responses and WebSocket upgrades. This
    one wraps ``send`` and only reads the status line.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("path", "").startswith(METRICS_PATH):
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        status_code = 500

        async def send_wrapper(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message.get("type") == "http.response.start":
                status_code = int(message.get("status", 500))
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            # The exception handler in main.py turns this into a 500, but the
            # handler runs *inside* the app, so by the time we get here the
            # status has usually already been sent. Record the failure anyway.
            status_code = 500
            raise
        finally:
            record_http_request(
                method=scope.get("method", "GET"),
                route=_route_template(scope),
                status=status_code,
                duration_seconds=time.perf_counter() - started,
            )


def setup_metrics(app: Any) -> bool:
    """
    Install ``/metrics`` and the timing middleware on a FastAPI/Starlette app.

    Idempotent: calling it twice (e.g. in tests that build several apps) is a
    no-op the second time. Returns True if instrumentation was installed.

    No-op and returns False when prometheus_client is not installed — the API
    keeps serving, it just has no ``/metrics`` endpoint.
    """
    if getattr(app.state, "prometheus_installed", False):
        return True

    if not PROMETHEUS_AVAILABLE:
        log.warning(
            "metrics.disabled",
            extra={"reason": "prometheus_client not installed; /metrics will not be served"},
        )
        return False

    # Mount the exposition app. A Mount on the bare path answers with a 307
    # redirect to "/metrics/", which some scrapers refuse to follow, so an
    # explicit route for the bare path is registered first (Starlette matches
    # routes before mounts, so this one wins) and both spellings return 200.
    if Response is not None:

        async def _exposition(request: Request) -> Response:
            return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

        app.add_api_route(
            METRICS_PATH,
            _exposition,
            methods=["GET"],
            include_in_schema=False,
            name="metrics",
        )

    app.mount(METRICS_PATH, make_asgi_app())
    app.add_middleware(PrometheusMiddleware)
    app.state.prometheus_installed = True
    log.info("metrics.installed", extra={"path": METRICS_PATH})
    return True


__all__ = [
    "METRICS_PATH",
    "PROMETHEUS_AVAILABLE",
    "RAG_ANSWERED",
    "RAG_DEGRADED",
    "RAG_NO_EVIDENCE",
    "RAG_OUTCOMES",
    "metrics_enabled",
    "record_claims",
    "record_contradictions",
    "record_http_request",
    "record_llm_cost",
    "record_llm_tokens",
    "record_rabbit_hole",
    "record_rag_query",
    "record_unverified_citations",
    "set_rabbit_holes_by_status",
    "setup_metrics",
]
