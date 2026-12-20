"""
Worker-side Prometheus instrumentation.

This is the workers' counterpart to ``api/app/metrics.py``. It exists as a
*separate* module on purpose: a worker must never import the API package (the
API image and the worker image are built from different Dockerfiles and only
share ``packages/``), and the two processes must never share a registry.

Design constraints, mirroring the API module:

* **Import-safe.** Importing this module creates metric objects and installs the
  LLM usage hook; it opens no sockets, starts no threads and reads no config
  beyond the environment. ``metrics_server.start_metrics_server()`` (called from
  the Celery ``worker_ready`` signal) is what actually serves them.
* **Degrades to no-ops.** ``prometheus_client`` is an optional dependency of the
  worker image. If it is missing this module still imports, the metric objects
  stay ``None`` and every ``record_*`` helper silently does nothing. A worker
  must never fail a task because telemetry is unavailable.
* **No ``prometheus_client`` imports at call sites.** Task code calls the
  ``record_*`` helpers below, so swapping the metrics library touches one file.

Metric catalogue (names deliberately identical to ``api/app/metrics.py`` so one
dashboard can query both jobs; the ``job`` label is what tells them apart):

  claims_total                                    counter
  contradictions_total                            counter
  llm_tokens_total{provider,model,kind}           counter
  llm_cost_usd_total{provider,model}              counter
  rabbit_holes_total{status}                      gauge  (parent-owned)

Why ``rabbit_holes_total`` is a gauge and not a counter
-------------------------------------------------------
A counter can only ever say "how many status *transitions* happened", which is a
different question from "how many rabbit holes are in each status right now" —
the question the dashboard panel and ``RabbitHoleFailureRateHigh`` ask. So it is
a gauge that reflects the current row counts, and the counts come from Postgres
(``SELECT status, count(*) FROM rabbit_holes GROUP BY status``), which is the
only authority on them.

That gauge is written **only by the parent process**, from a refresher thread
owned by the metrics server. In ``PROMETHEUS_MULTIPROC_DIR`` mode a gauge is
aggregated across processes (``multiprocess_mode="livesum"``), so if every
prefork child also set its own copy of the absolute count the exported value
would be N times the truth. One writer, one value. ``set_rabbit_hole_status``
therefore refreshes the gauge immediately when it runs in the parent, and relies
on the periodic refresher when it runs in a child — see
``record_rabbit_hole_status``.

See ``deploy/RUNBOOK.md`` § 11 for the end-to-end pipeline and how to verify it.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Final

import structlog

log = structlog.get_logger(__name__)

# The statuses the pipeline can put a rabbit hole in. Kept in sync with
# ``workers.utils.db.TERMINAL_STATUSES`` and the API's ``set_rabbit_holes_by_status``.
RABBIT_HOLE_STATUSES: Final[tuple[str, ...]] = ("pending", "running", "completed", "failed")

# Token kinds (the `kind` label on llm_tokens_total). Anything else is passed
# through, so a caller can add e.g. "cached" without changing this module.
PROMPT_KIND: Final[str] = "prompt"
COMPLETION_KIND: Final[str] = "completion"

# ── Optional dependency ───────────────────────────────────────────────────────
# Broad except: a broken or partial install must not stop a worker booting.
try:  # pragma: no cover - exercised by the "no prometheus_client" path
    from prometheus_client import CollectorRegistry, Counter, Gauge

    PROMETHEUS_AVAILABLE = True
except Exception:  # pragma: no cover
    CollectorRegistry = Counter = Gauge = None  # type: ignore[assignment,misc]
    PROMETHEUS_AVAILABLE = False


def metrics_enabled() -> bool:
    """True when prometheus_client is importable and the worker metrics exist."""
    return PROMETHEUS_AVAILABLE


# ── Registry ─────────────────────────────────────────────────────────────────
# A dedicated registry, not the process-wide default one. Two reasons:
#   1. the API's metrics module registers the *same* metric names in the default
#      registry, and anything that imports both in one process (a test, a REPL)
#      would otherwise raise ``Duplicated timeseries in CollectorRegistry``;
#   2. the scrape registry is built separately in ``metrics_server`` — in
#      multiprocess mode it is a fresh registry fed by ``MultiProcessCollector``,
#      and keeping the metric objects out of it prevents double counting.
REGISTRY: Any = CollectorRegistry() if PROMETHEUS_AVAILABLE else None

# ── Metric objects ────────────────────────────────────────────────────────────
# ``None`` when prometheus_client is absent; every helper below guards on that.

CLAIMS: Any = None
CONTRADICTIONS: Any = None
LLM_TOKENS: Any = None
LLM_COST: Any = None
RABBIT_HOLES: Any = None

if PROMETHEUS_AVAILABLE:
    CLAIMS = Counter(
        "claims_total",
        "Claims ingested into the knowledge graph by the extraction worker.",
        registry=REGISTRY,
    )
    CONTRADICTIONS = Counter(
        "contradictions_total",
        "CONTRADICTS edges written by the contradiction engine.",
        registry=REGISTRY,
    )
    LLM_TOKENS = Counter(
        "llm_tokens_total",
        "LLM tokens consumed, by provider, model and kind (prompt/completion).",
        ["provider", "model", "kind"],
        registry=REGISTRY,
    )
    LLM_COST = Counter(
        "llm_cost_usd_total",
        "Cumulative estimated LLM spend in USD, by provider and model.",
        ["provider", "model"],
        registry=REGISTRY,
    )
    RABBIT_HOLES = Gauge(
        "rabbit_holes_total",
        "Rabbit holes by current status (pending/running/completed/failed).",
        ["status"],
        registry=REGISTRY,
        # Only the parent process ever writes this gauge (see the module
        # docstring), so summing across live processes yields the real count
        # instead of N copies of it.
        multiprocess_mode="livesum",
    )


# ── Counters ─────────────────────────────────────────────────────────────────


def record_claims(count: int = 1) -> None:
    """
    Count claims written to the graph.

    Call with the number of claims a write actually linked, not the number the
    model proposed — a claim whose span could not be located is dropped before
    the write and must not be counted. ``MERGE`` is idempotent, so a redelivered
    task re-counts the same claims; treat the value as an upper bound on unique
    claims per window.
    """
    if CLAIMS is None or count <= 0:
        return
    try:
        CLAIMS.inc(float(count))
    except Exception:
        log.debug("metrics.record_claims_failed", exc_info=True)


def record_contradictions(count: int = 1) -> None:
    """Count CONTRADICTS edges written by the contradiction engine."""
    if CONTRADICTIONS is None or count <= 0:
        return
    try:
        CONTRADICTIONS.inc(float(count))
    except Exception:
        log.debug("metrics.record_contradictions_failed", exc_info=True)


def record_llm_tokens(provider: str, model: str, kind: str, tokens: int) -> None:
    """Count LLM tokens. ``kind`` is ``prompt`` or ``completion``."""
    if LLM_TOKENS is None or tokens <= 0:
        return
    try:
        LLM_TOKENS.labels(str(provider or "unknown"), str(model or "unknown"), str(kind)).inc(
            float(tokens)
        )
    except Exception:
        log.debug("metrics.record_llm_tokens_failed", exc_info=True)


def record_llm_cost(provider: str, model: str, cost_usd: float) -> None:
    """Add estimated spend for one LLM call, as accounted by the client itself."""
    if LLM_COST is None or not cost_usd or cost_usd < 0:
        return
    try:
        LLM_COST.labels(str(provider or "unknown"), str(model or "unknown")).inc(float(cost_usd))
    except Exception:
        log.debug("metrics.record_llm_cost_failed", exc_info=True)


def record_llm_completion(completion: Any) -> None:
    """
    Record one ``rhm_llm_client.Completion``: its tokens and its cost.

    This is the function handed to ``rhm_llm_client.set_usage_hook`` below, so
    it is called for *every* chat completion in the process — extraction,
    contradiction adjudication, credibility, expansion — without any of those
    call sites knowing that metrics exist. It is defensive about the object's
    shape because the client is a separate distribution.
    """
    if LLM_TOKENS is None and LLM_COST is None:
        return
    provider = str(getattr(completion, "provider", "") or "unknown")
    model = str(getattr(completion, "model", "") or "unknown")
    try:
        input_tokens = int(getattr(completion, "input_tokens", 0) or 0)
        output_tokens = int(getattr(completion, "output_tokens", 0) or 0)
        cost = float(getattr(completion, "cost_usd", 0.0) or 0.0)
    except (TypeError, ValueError):
        log.debug("metrics.llm_usage_unreadable", exc_info=True)
        return
    record_llm_tokens(provider, model, PROMPT_KIND, input_tokens)
    record_llm_tokens(provider, model, COMPLETION_KIND, output_tokens)
    record_llm_cost(provider, model, cost)


# ── LLM usage hook ───────────────────────────────────────────────────────────


def install_llm_usage_hook() -> bool:
    """
    Point the LLM client's process-wide usage hook at :func:`record_llm_completion`.

    Idempotent and best-effort: returns False when ``rhm_llm_client`` is not
    importable (an old image) or the installed client predates the hook.
    """
    try:
        from rhm_llm_client.client import set_usage_hook
    except Exception:  # pragma: no cover - old/absent client package
        log.debug("metrics.llm_usage_hook_unavailable", exc_info=True)
        return False
    try:
        set_usage_hook(record_llm_completion)
        return True
    except Exception:  # pragma: no cover
        log.warning("metrics.llm_usage_hook_install_failed", exc_info=True)
        return False


# Installed at import time so a task cannot forget to do it. Importing this
# module is how a task module gets ``record_claims``/``record_contradictions``,
# so by the time any task runs, the hook is in place. Registering a callback is
# the only side effect, and it is harmless when prometheus_client is absent
# (the hook itself becomes a no-op).
LLM_USAGE_HOOK_INSTALLED: Final[bool] = install_llm_usage_hook()


# ── Rabbit holes by status (parent-owned gauge) ──────────────────────────────

# True only in the process that owns the gauge — the Celery parent, which is
# where the metrics server runs. Set by ``metrics_server.start_metrics_server``.
_owns_gauge = False
_refresh_lock = threading.Lock()
_last_refresh = 0.0
# Minimum spacing between on-demand refreshes triggered by status changes, so a
# burst of transitions cannot turn into a query storm against Postgres.
_MIN_REFRESH_INTERVAL_SECONDS: Final[float] = 1.0
_refresher_thread: threading.Thread | None = None
_refresher_stop = threading.Event()
_last_failure_log = 0.0
_FAILURE_LOG_INTERVAL_SECONDS: Final[float] = 60.0


def claim_gauge_ownership() -> None:
    """Mark this process as the one that writes ``rabbit_holes_total``."""
    global _owns_gauge
    _owns_gauge = True


def owns_gauge() -> bool:
    """True when this process is the gauge's writer (the Celery parent)."""
    return _owns_gauge


def set_rabbit_holes_by_status(counts: dict[str, int]) -> None:
    """
    Replace the per-status gauge from a ``{status: count}`` mapping.

    Statuses absent from the mapping are set to zero, so a status that no longer
    exists stops being reported. No-op in a process that does not own the gauge.
    """
    if RABBIT_HOLES is None or not _owns_gauge:
        return
    try:
        for status in RABBIT_HOLE_STATUSES:
            RABBIT_HOLES.labels(status).set(float(counts.get(status, 0)))
    except Exception:
        log.debug("metrics.set_rabbit_holes_failed", exc_info=True)


def refresh_rabbit_hole_counts() -> bool:
    """
    Re-read the per-status counts from Postgres and publish them on the gauge.

    Returns True when the gauge was updated. Failure is logged at warning level
    and leaves the previous value in place: a dashboard showing a slightly stale
    count is much better than a scrape that fails.
    """
    if RABBIT_HOLES is None or not _owns_gauge:
        return False

    try:
        from workers.utils.db import count_rabbit_holes_by_status

        counts = count_rabbit_holes_by_status()
    except Exception as exc:
        # Throttled: the refresher runs every WORKER_METRICS_REFRESH_SECONDS, so
        # an unreachable Postgres would otherwise log a warning four times a
        # minute for as long as the outage lasts.
        global _last_failure_log
        now = time.monotonic()
        if now - _last_failure_log >= _FAILURE_LOG_INTERVAL_SECONDS:
            _last_failure_log = now
            log.warning(
                "metrics.rabbit_hole_count_failed",
                error=str(exc),
                error_type=type(exc).__name__,
                action="gauge keeps its previous value; this warning is throttled",
            )
        else:
            log.debug("metrics.rabbit_hole_count_failed", error=str(exc))
        return False

    set_rabbit_holes_by_status(counts)
    return True


def record_rabbit_hole_status(status: str, *, count: int | None = None) -> None:
    """
    Report a rabbit-hole status change.

    ``workers.utils.db.set_rabbit_hole_status`` calls this after it wins the
    compare-and-set, so the call site reads as "this hole is now ``status``".

    Two regimes, because of how prefork works:

    * **Parent process** (owns the gauge): the gauge is re-read from Postgres
      immediately, rate-limited to one query per second. The status argument is
      only used for the log line — the truth is the row counts, never an
      increment, because an increment cannot express a hole *leaving* a status.
    * **Child process** (a task): it cannot write the parent's gauge, and writing
      its own copy in multiprocess mode would multiply the exported count by the
      concurrency. It logs and returns; the parent's periodic refresher picks the
      change up within ``WORKER_METRICS_REFRESH_SECONDS``.

    With ``count`` supplied and the gauge owned, the value for that one status is
    set directly (for callers that already have a fresh count in hand).
    """
    global _last_refresh

    if RABBIT_HOLES is None:
        return

    if count is not None and _owns_gauge:
        try:
            RABBIT_HOLES.labels(str(status)).set(float(count))
        except Exception:
            log.debug("metrics.record_rabbit_hole_failed", exc_info=True)
        return

    if not _owns_gauge:
        log.debug("metrics.rabbit_hole_status_child_process", status=str(status))
        return

    with _refresh_lock:
        now = time.monotonic()
        if now - _last_refresh < _MIN_REFRESH_INTERVAL_SECONDS:
            # The refresher thread will catch up; do not queue another query.
            return
        _last_refresh = now
        refresh_rabbit_hole_counts()


def start_status_refresher(interval_seconds: float | None = None) -> bool:
    """
    Start the parent-process thread that keeps ``rabbit_holes_total`` current.

    Idempotent: a second call is a no-op. Returns False when there is nothing to
    do (no prometheus_client, this process does not own the gauge) or the thread
    was already running.
    """
    global _refresher_thread

    if RABBIT_HOLES is None or not _owns_gauge:
        return False
    if _refresher_thread is not None and _refresher_thread.is_alive():
        return False

    interval = interval_seconds
    if interval is None:
        try:
            interval = float(os.environ.get("WORKER_METRICS_REFRESH_SECONDS", "15"))
        except ValueError:
            interval = 15.0
    interval = max(float(interval), 1.0)

    _refresher_stop.clear()

    def _loop() -> None:
        # First pass immediately so the gauge exists before the first scrape.
        while not _refresher_stop.is_set():
            refresh_rabbit_hole_counts()
            if _refresher_stop.wait(interval):
                return

    thread = threading.Thread(target=_loop, name="rhm-rabbit-hole-gauge", daemon=True)
    _refresher_thread = thread
    thread.start()
    log.info("metrics.rabbit_hole_refresher_started", interval_seconds=interval)
    return True


def stop_status_refresher(timeout: float = 2.0) -> None:
    """Stop the refresher thread (used by tests and by a clean shutdown)."""
    global _refresher_thread
    _refresher_stop.set()
    thread = _refresher_thread
    if thread is not None:
        thread.join(timeout=timeout)
    _refresher_thread = None


__all__ = [
    "RABBIT_HOLE_STATUSES",
    "REGISTRY",
    "claim_gauge_ownership",
    "install_llm_usage_hook",
    "metrics_enabled",
    "owns_gauge",
    "record_claims",
    "record_contradictions",
    "record_llm_completion",
    "record_llm_cost",
    "record_llm_tokens",
    "record_rabbit_hole_status",
    "refresh_rabbit_hole_counts",
    "set_rabbit_holes_by_status",
    "start_status_refresher",
    "stop_status_refresher",
]
