"""
A scrapeable ``/metrics`` endpoint for the Celery workers.

Why this exists
---------------
``api/app/metrics.py`` instruments the **API process**. Most of the interesting
pipeline work — claim extraction, contradiction adjudication, every LLM call —
happens in Celery workers, which serve no HTTP at all. Without an endpoint of
their own, ``claims_total``, ``contradictions_total``, ``llm_tokens_total`` and
``llm_cost_usd_total`` were defined but never scraped, and the dashboard panels
built on them could only ever say "No data".

The multiprocess problem (read this before changing anything)
------------------------------------------------------------
``celery worker -c 4`` prefork-forks four child processes. Each has its own
memory, so a counter incremented in a child is invisible to the parent, and a
scrape hits *one* process. Four children plus one parent would mean five
disjoint registries: a scrape would report whichever slice happened to answer,
and the numbers would jump around at random. Two options:

1. **celery-exporter / a pushgateway** — an extra service, and a push model that
   makes counters sticky across restarts (a pushgateway never resets, so
   ``increase()`` over a restart is wrong).
2. **``PROMETHEUS_MULTIPROC_DIR``** — prometheus_client's own multiprocess mode.
   Every process memory-maps its values into a file in one directory; the
   scraper merges all the files. Counters from children aggregate exactly the
   way you would want, and a child that is recycled by
   ``--max-tasks-per-child`` leaves its counter file behind, so the accumulated
   total survives it.

We use (2). It is the library's supported answer to exactly this problem, it
adds no service, and the failure modes are well understood:

* The env var must be set **before** ``prometheus_client`` is first imported —
  the value implementation is chosen at import. Compose sets it in the
  container environment, so that holds. Changing it at runtime does nothing.
* The directory must be writable by every process and **local to one worker
  container**. Do not point two worker containers at a shared volume: their
  counters would be summed into one nonsense series.
* Gauges cannot be merged by "sum" the way counters can. ``rabbit_holes_total``
  is therefore written only by the parent process, with
  ``multiprocess_mode="livesum"`` — see ``workers.observability``.
* Stale files from killed children are harmless for counters (that is the point)
  and are the reason the gauge has a single writer.

If ``PROMETHEUS_MULTIPROC_DIR`` is unset the server still works: it serves the
in-process registry, which is correct for ``-c 1``, for the solo pool, and for
tests. ``/metrics`` then reports only the process that answers the scrape — see
the warning this module logs at startup.
"""

from __future__ import annotations

import os
import threading
from typing import Any, Final

import structlog

log = structlog.get_logger(__name__)

#: Port the workers expose metrics on. One port is enough for every worker
#: service because each runs in its own container/network namespace; override
#: with ``WORKER_METRICS_PORT`` if two workers share a host network.
DEFAULT_PORT: Final[int] = 9101
DEFAULT_ADDR: Final[str] = "0.0.0.0"

_lock = threading.Lock()
_started = False
_server: Any = None
_thread: Any = None


def multiprocess_dir() -> str | None:
    """The configured ``PROMETHEUS_MULTIPROC_DIR``, or None when unset."""
    value = os.environ.get("PROMETHEUS_MULTIPROC_DIR", "").strip()
    return value or None


def prepare_multiprocess_dir() -> str | None:
    """
    Create ``PROMETHEUS_MULTIPROC_DIR`` and make sure it is usable.

    Returns the path, or None when the variable is unset (single-process mode).

    **Cleaning.** Files are only removed when ``RHM_METRICS_RESET_ON_START`` is
    truthy, and then only ``*.db`` files inside the directory — never the
    directory itself, never anything else in it. Wiping is *not* the default
    because this function runs from ``worker_ready``, i.e. *after* the prefork
    children exist; deleting their files then would throw away counters they had
    already recorded. In the normal deployment the directory is a container-local
    ``/tmp`` path, which starts empty with the container, so nothing needs
    clearing. Set the flag when you mount the directory on a persistent volume
    and want each worker start to reset the totals.
    """
    path = multiprocess_dir()
    if path is None:
        return None

    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        log.error(
            "metrics.multiproc_dir_unusable",
            path=path,
            error=str(exc),
            action="falling back to single-process mode; counters will be per-process",
        )
        return None

    if not os.access(path, os.W_OK):
        log.error(
            "metrics.multiproc_dir_not_writable",
            path=path,
            action="falling back to single-process mode; counters will be per-process",
        )
        return None

    if os.environ.get("RHM_METRICS_RESET_ON_START", "0").strip().lower() not in (
        "0",
        "",
        "false",
        "no",
    ):
        removed = 0
        try:
            for name in os.listdir(path):
                if not name.endswith(".db"):
                    continue
                try:
                    os.remove(os.path.join(path, name))
                    removed += 1
                except OSError:
                    # A file another process still holds open: leave it alone.
                    continue
        except OSError as exc:  # pragma: no cover - directory vanished mid-listing
            log.warning("metrics.multiproc_reset_failed", path=path, error=str(exc))
        else:
            log.info("metrics.multiproc_dir_reset", path=path, files_removed=removed)

    return path


def purge_stale_live_gauges() -> int:
    """
    Delete ``gauge_<live-mode>_<pid>.db`` files whose process is gone.

    Counters *must* keep their files after a child dies — that is how the total
    survives ``--max-tasks-per-child`` recycling. Live gauges must not: their
    files are summed across processes, so a dead writer's value would keep being
    added forever. The only live gauge here is ``rabbit_holes_total``, written by
    the parent alone; this makes the gauge correct even when the directory
    survives a worker restart (a mounted volume rather than the container-local
    ``/tmp`` we recommend).

    Returns the number of files removed. Best-effort; never raises.
    """
    path = multiprocess_dir()
    if path is None:
        return 0
    try:
        from prometheus_client import multiprocess
    except Exception:  # pragma: no cover
        return 0

    removed = 0
    try:
        names = os.listdir(path)
    except OSError:  # pragma: no cover
        return 0

    for name in names:
        # gauge_livesum_<pid>.db / gauge_liveall_<pid>.db
        if not name.startswith("gauge_live") or not name.endswith(".db"):
            continue
        pid_text = name.rsplit("_", 1)[-1][: -len(".db")]
        try:
            pid = int(pid_text)
        except ValueError:
            continue
        if pid == os.getpid():
            continue
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            try:
                multiprocess.mark_process_dead(pid, path=path)
                removed += 1
            except OSError:
                continue
        except PermissionError:
            # A pid we do not own but which exists: leave it alone.
            continue
    if removed:
        log.info("metrics.stale_gauges_purged", path=path, files_removed=removed)
    return removed


def build_registry() -> Any:
    """
    Build the registry the HTTP handler will render.

    * multiprocess mode: a fresh ``CollectorRegistry`` fed by
      ``MultiProcessCollector``, which reads every ``*.db`` file in the directory
      at each scrape. Note it must be a *fresh* registry — handing it the
      in-process registry would count this process's values twice.
    * single-process mode: the worker metrics registry from
      ``workers.observability``, so the metrics the tasks increment are the ones
      that get served.

    Returns None when prometheus_client is unavailable.
    """
    try:
        from prometheus_client import CollectorRegistry, multiprocess

        from workers.observability import REGISTRY
    except Exception:  # pragma: no cover - prometheus_client missing
        log.warning(
            "metrics.disabled",
            reason="prometheus_client is not installed; workers will not serve /metrics",
        )
        return None

    if REGISTRY is None:  # pragma: no cover - import succeeded but metrics failed
        return None

    if multiprocess_dir() is None:
        return REGISTRY

    registry = CollectorRegistry()
    try:
        multiprocess.MultiProcessCollector(registry)
    except ValueError as exc:  # pragma: no cover - directory disappeared
        log.error(
            "metrics.multiproc_collector_failed",
            error=str(exc),
            action="serving the in-process registry instead; counters are per-process",
        )
        return REGISTRY
    return registry


def start_metrics_server(
    port: int | None = None,
    addr: str | None = None,
) -> bool:
    """
    Serve Prometheus metrics from a daemon thread in this process.

    Call it **once per process**, from the Celery ``worker_ready`` signal — that
    signal fires in the parent (the process that owns the pool), which is what
    we want: the parent is long-lived, and in multiprocess mode the files it
    writes are shared with the children anyway.

    Idempotent: the second and later calls return True without starting a second
    server. Returns False when metrics cannot be served (no prometheus_client, or
    the port is already bound) — never raises, because a worker that cannot
    expose metrics must still process tasks.

    Also claims gauge ownership and starts the ``rabbit_holes_total`` refresher
    for this process.
    """
    global _started, _server, _thread

    with _lock:
        if _started:
            return True

        try:
            from prometheus_client import start_http_server
        except Exception:  # pragma: no cover - prometheus_client missing
            log.warning(
                "metrics.disabled",
                reason="prometheus_client is not installed; workers will not serve /metrics",
            )
            return False

        # Order matters: the multiprocess directory must exist before
        # MultiProcessCollector is constructed, or it raises and we would fall
        # back to the in-process registry without ever having tried.
        prepare_multiprocess_dir()
        purge_stale_live_gauges()

        registry = build_registry()
        if registry is None:
            return False

        resolved_port = port if port is not None else _int_env("WORKER_METRICS_PORT", DEFAULT_PORT)
        resolved_addr = (
            addr
            if addr is not None
            else os.environ.get("WORKER_METRICS_ADDR", DEFAULT_ADDR).strip() or DEFAULT_ADDR
        )

        try:
            server, thread = start_http_server(
                port=resolved_port, addr=resolved_addr, registry=registry
            )
        except OSError as exc:
            log.error(
                "metrics.server_bind_failed",
                port=resolved_port,
                addr=resolved_addr,
                error=str(exc),
                action="another process may already be serving this port; "
                "worker continues without /metrics",
            )
            return False
        except Exception:  # pragma: no cover - defensive
            log.exception("metrics.server_start_failed")
            return False

        _server = server
        _thread = thread
        _started = True

        mode = "multiprocess" if multiprocess_dir() else "single-process"
        if mode == "single-process":
            log.warning(
                "metrics.single_process_mode",
                hint="PROMETHEUS_MULTIPROC_DIR is unset; with --concurrency > 1 the "
                "counters are split across prefork children and a scrape reports "
                "whichever child answered. Set it to a container-local directory.",
            )
        log.info(
            "metrics.server_started",
            port=resolved_port,
            addr=resolved_addr,
            mode=mode,
            multiproc_dir=multiprocess_dir(),
        )

        # The by-status gauge is owned by this process only. Doing this here (and
        # not at import) keeps "started the server" and "writes the gauge" the
        # same fact.
        try:
            from workers import observability

            observability.claim_gauge_ownership()
            observability.start_status_refresher()
        except Exception:  # pragma: no cover - defensive
            log.exception("metrics.gauge_refresher_failed")

        return True


def stop_metrics_server() -> None:
    """Shut the server down (tests and clean shutdowns). Safe to call twice."""
    global _started, _server, _thread

    with _lock:
        server, _server = _server, None
        _started = False
        _thread = None
    if server is not None:
        try:
            server.shutdown()
        except Exception:  # pragma: no cover
            log.debug("metrics.server_shutdown_failed", exc_info=True)

    try:
        from workers import observability

        observability.stop_status_refresher()
    except Exception:  # pragma: no cover
        log.debug("metrics.refresher_stop_failed", exc_info=True)


def metrics_server_running() -> bool:
    """True when this process is serving ``/metrics``."""
    return _started


def metrics_url(port: int | None = None) -> str:
    """The URL the scrape config should use, for logs and docs."""
    resolved = port if port is not None else _int_env("WORKER_METRICS_PORT", DEFAULT_PORT)
    return f"http://127.0.0.1:{resolved}/metrics"


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning("metrics.bad_port_env", name=name, value=raw, default=default)
        return default
    return value if 0 < value < 65536 else default


__all__ = [
    "DEFAULT_ADDR",
    "DEFAULT_PORT",
    "build_registry",
    "metrics_server_running",
    "metrics_url",
    "multiprocess_dir",
    "prepare_multiprocess_dir",
    "purge_stale_live_gauges",
    "start_metrics_server",
    "stop_metrics_server",
]
