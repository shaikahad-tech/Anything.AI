"""
Celery application — broker: Redis, backend: Redis.

Queues (keep ``task_routes`` consistent with these three names):
  crawl         — topic expansion, crawl dispatch, pipeline orchestration, maintenance
  extraction    — NER + claim extraction, timeline
  contradiction — contradiction detection + credibility

Hardening notes
---------------
* **Time limits.** Every task has a soft limit (raises ``SoftTimeLimitExceeded``
  inside the task, so it can mark its job failed) and a hard limit (kills the
  process). Crawls are the long ones; the defaults are deliberately short so a
  task that forgets an annotation cannot hold a worker slot forever.
* **Retry policy per queue** lives in ``TASK_ANNOTATIONS`` — one place, keyed by
  the same task names the API dispatches by. It is also the source of truth for
  how long a stage may legitimately run (see ``MAX_STAGE_SECONDS``).
* **No job left ``running``.** Three layers, because no single one is sufficient:
  1. ``on_task_failure`` (a raised exception, a hard time limit, a lost pool
     child) writes the terminal state — except when the message was *requeued*
     (``task_reject_on_worker_lost``), where it records a retry instead (P5);
  2. ``sweep_stuck_jobs`` (beat, every ``SWEEP_INTERVAL_SECONDS``) selects stale
     *job* rows with ``FOR UPDATE SKIP LOCKED``, skips any stage whose heartbeat
     is still fresh, and then reconciles the rabbit hole (P1, P4);
  3. the reconciliation pass also finds holes that are non-terminal but have no
     non-terminal jobs — the state a ``SIGKILL``/OOM leaves behind when the job
     row was already failed — and closes them (P1).
* **``result_expires`` outlives the whole pipeline** (P6): a chord header result
  that expires before its siblings finish makes the body fire with missing
  entries.
* **``broker_transport_options`` bound the socket** (P15) so a wedged broker
  cannot block a producer or a worker forever.
* Every task that can be retried is written to be idempotent at the stage level
  (deterministic source/claim ids, ``MERGE`` in Neo4j, ``CHECKED`` edges for
  adjudicated pairs), which is what makes ``acks_late`` + ``reject_on_worker_lost``
  safe: a redelivered task rewrites the same rows instead of duplicating them.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any, Final

import structlog
from celery import Celery
from celery.exceptions import TimeLimitExceeded, WorkerLostError
from celery.signals import task_failure, worker_ready
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from workers.utils.db import SYNC_DATABASE_URL, set_rabbit_hole_status, update_job_status

log = structlog.get_logger(__name__)

BROKER_URL = os.environ.get("CELERY_BROKER_URL", "redis://localhost:6379/1")
RESULT_BACKEND = os.environ.get("CELERY_RESULT_BACKEND", "redis://localhost:6379/2")

SWEEP_INTERVAL_SECONDS = int(os.environ.get("SWEEP_INTERVAL_SECONDS", "900"))

SWEEP_STUCK_JOBS_TASK = "workers.maintenance.sweep_stuck_jobs"

#: Heartbeat key written by a live stage (P4). ``workers.pipeline.heartbeat``
#: refreshes it; the sweeper refuses to fail a job whose heartbeat is fresh.
HEARTBEAT_KEY_PREFIX: Final[str] = "rhm:pipeline:heartbeat:"
HEARTBEAT_TTL_SECONDS: Final[int] = int(os.environ.get("STAGE_HEARTBEAT_TTL_SECONDS", "300"))

#: Every task in ``workers/pipeline.py``. Annotations are looked up by exact
#: name (Celery's ``task_annotations`` does not expand globs), so they are listed.
PIPELINE_TASK_NAMES: tuple[str, ...] = (
    "workers.pipeline.run_pipeline_task",
    "workers.pipeline.extraction_fanout_task",
    "workers.pipeline.finalize_hole_task",
    "workers.pipeline.finalize_when_quiet_task",
    "workers.pipeline.mark_hole_complete_task",
    "workers.pipeline.mark_hole_failed_task",
)

_ORCHESTRATOR_ANNOTATION: dict[str, Any] = {
    "soft_time_limit": 180,
    "time_limit": 240,
    "max_retries": 0,  # a retried orchestrator would expand and crawl twice
}

#: Retry policy, per task. Defined before the app so the sweep threshold can be
#: derived from the same numbers the workers actually enforce (P4).
TASK_ANNOTATIONS: Final[dict[str, dict[str, Any]]] = {
    "workers.tasks.expansion.expand_topic_task": {
        "soft_time_limit": 120,
        "time_limit": 180,
        "max_retries": 3,
        "default_retry_delay": 10,
        "retry_backoff": True,
        "retry_jitter": True,
    },
    "workers.tasks.expansion.expand_entity_task": {
        "soft_time_limit": 120,
        "time_limit": 180,
        "max_retries": 3,
        "default_retry_delay": 10,
        "retry_backoff": True,
        "retry_jitter": True,
    },
    # Crawls: long. Playwright fallbacks and transcript fetches are slow.
    "workers.tasks.crawl_article.crawl_article_task": {
        "soft_time_limit": 900,
        "time_limit": 1020,
        "max_retries": 3,
        "default_retry_delay": 30,
        "retry_backoff": True,
        "retry_backoff_max": 600,
        "retry_jitter": True,
        "rate_limit": "30/m",
    },
    "workers.tasks.crawl_reddit.crawl_reddit_task": {
        "soft_time_limit": 600,
        "time_limit": 720,
        "max_retries": 3,
        "default_retry_delay": 60,
        "retry_backoff": True,
        "retry_backoff_max": 600,
        "retry_jitter": True,
        "rate_limit": "10/m",
    },
    "workers.tasks.crawl_youtube.crawl_youtube_task": {
        "soft_time_limit": 420,
        "time_limit": 540,
        "max_retries": 3,
        "default_retry_delay": 60,
        "retry_backoff": True,
        "retry_backoff_max": 600,
        "retry_jitter": True,
        "rate_limit": "5/m",
    },
    "workers.tasks.crawl_papers.crawl_papers_task": {
        "soft_time_limit": 300,
        "time_limit": 420,
        "max_retries": 3,
        "default_retry_delay": 30,
        "retry_backoff": True,
        "retry_backoff_max": 600,
        "retry_jitter": True,
        "rate_limit": "10/m",
    },
    # Extraction calls an LLM per chunk, so it needs headroom — but it must
    # fail fast enough that a wedged provider does not hold the chord open.
    "workers.tasks.extraction.extraction_task": {
        "soft_time_limit": 900,
        "time_limit": 1020,
        "max_retries": 4,
        "default_retry_delay": 60,
        "retry_backoff": True,
        "retry_backoff_max": 900,
        "retry_jitter": True,
    },
    "workers.tasks.contradiction.contradiction_task": {
        "soft_time_limit": 900,
        "time_limit": 1020,
        "max_retries": 3,
        "default_retry_delay": 60,
        "retry_backoff": True,
        "retry_backoff_max": 900,
        "retry_jitter": True,
    },
    "workers.tasks.timeline.timeline_task": {
        "soft_time_limit": 600,
        "time_limit": 720,
        "max_retries": 3,
        "default_retry_delay": 30,
        "retry_backoff": True,
        "retry_jitter": True,
    },
    "workers.tasks.credibility.score_source_task": {
        "soft_time_limit": 120,
        "time_limit": 180,
        "max_retries": 3,
        "default_retry_delay": 10,
        "retry_backoff": True,
    },
    # Orchestration tasks are cheap (they enqueue work, they do not do it), and
    # they must never be retried blindly — a retried orchestrator would expand
    # and crawl twice. Celery annotations match exact task names or '*', not
    # globs, so every pipeline task is listed.
    **{name: dict(_ORCHESTRATOR_ANNOTATION) for name in PIPELINE_TASK_NAMES},
    "workers.maintenance.sweep_stuck_jobs": {
        "soft_time_limit": 120,
        "time_limit": 180,
        "max_retries": 0,
    },
}


def stage_lifetime_seconds(annotation: dict[str, Any]) -> int:
    """Worst-case wall-clock lifetime of one task, including every retry."""
    attempt = max(
        int(annotation.get("time_limit") or 0),
        int(annotation.get("soft_time_limit") or 0),
    )
    retries = int(annotation.get("max_retries") or 0)
    delay = int(annotation.get("default_retry_delay") or 30)
    backoff_cap = int(annotation.get("retry_backoff_max") or delay * (2**retries))
    backoff = sum(min(delay * (2**attempt_no), backoff_cap) for attempt_no in range(retries))
    return attempt * (retries + 1) + backoff


#: The longest a single stage can legitimately be alive (P4). Derived from the
#: configured time limits and retry policy, so raising a time limit raises the
#: sweep threshold with it instead of leaving a hardcoded 60 minutes behind.
MAX_STAGE_SECONDS: Final[int] = max(
    stage_lifetime_seconds(annotation) for annotation in TASK_ANNOTATIONS.values()
)

#: A job older than this is orphaned. Twice the worst-case stage lifetime: a
#: stage can be alive for ``MAX_STAGE_SECONDS`` and the sweep must never race a
#: task that is about to write its own terminal state.
STUCK_JOB_SECONDS: Final[int] = int(os.environ.get("STUCK_JOB_SECONDS", "0")) or (
    MAX_STAGE_SECONDS * 2
)
#: Kept for backwards compatibility with dashboards/log queries.
STUCK_JOB_MINUTES: Final[int] = max(1, STUCK_JOB_SECONDS // 60)

#: Result backend TTL (P6). A chord header's worst-case lifetime is the sum of
#: its stages (~8700 s for a two-level chord with retries); a shorter
#: ``result_expires`` lets a header result vanish before its siblings finish, and
#: the body then fires with missing entries. 24 h clears it with margin.
RESULT_EXPIRES_SECONDS: Final[int] = int(os.environ.get("CELERY_RESULT_EXPIRES", str(24 * 3600)))

app = Celery(
    "rhm",
    broker=BROKER_URL,
    backend=RESULT_BACKEND,
    include=[
        "workers.pipeline",
        "workers.tasks.expansion",
        "workers.tasks.crawl_article",
        "workers.tasks.crawl_reddit",
        "workers.tasks.crawl_youtube",
        "workers.tasks.crawl_papers",
        "workers.tasks.extraction",
        "workers.tasks.contradiction",
        "workers.tasks.timeline",
        "workers.tasks.credibility",
    ],
)

app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,  # don't ack until task finishes (survives worker restart)
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,  # one task at a time per worker slot — important for long-running crawls
    task_routes={
        "workers.tasks.expansion.*": {"queue": "crawl"},
        "workers.tasks.crawl_*": {"queue": "crawl"},
        "workers.tasks.extraction.*": {"queue": "extraction"},
        "workers.tasks.contradiction.*": {"queue": "contradiction"},
        "workers.tasks.timeline.*": {"queue": "extraction"},
        "workers.tasks.credibility.*": {"queue": "contradiction"},
        # Orchestration and maintenance ride on the crawl queue: they are cheap,
        # they enqueue work rather than doing it, and the API already dispatches
        # expansion there.
        "workers.pipeline.*": {"queue": "crawl"},
        "workers.maintenance.*": {"queue": "crawl"},
    },
    # --- defaults, overridden per task below ---------------------------------
    task_default_retry_delay=30,
    task_max_retries=5,
    task_soft_time_limit=300,  # 5 min default soft limit
    task_time_limit=360,  # hard kill 60s after the soft limit
    task_track_started=True,
    # P6: longer than the worst-case chord header lifetime (see RESULT_EXPIRES_SECONDS).
    result_expires=RESULT_EXPIRES_SECONDS,
    # --- retry policy, per task ---------------------------------------------
    # retry_backoff + retry_jitter spread a thundering herd of crawls that all
    # hit the same rate limit; max_retries caps the cost of a permanently broken
    # source. Every task listed here is idempotent on retry (see module docstring).
    task_annotations=TASK_ANNOTATIONS,
    # --- beat ------------------------------------------------------------------
    # Requires a beat process (``celery -A workers.celery_app beat``). The sweep
    # is the safety net for jobs whose worker died without a signal and whose
    # task id never came back.
    beat_schedule={
        "sweep-stuck-jobs": {
            "task": SWEEP_STUCK_JOBS_TASK,
            "schedule": float(SWEEP_INTERVAL_SECONDS),
        },
    },
    # --- broker ---------------------------------------------------------------
    broker_connection_retry_on_startup=True,
    broker_connection_max_retries=10,
    # P15: bound every socket operation on the producer and the consumer. Without
    # these a wedged broker blocks a dispatch (or a worker) indefinitely instead
    # of raising and letting the retry policy work.
    broker_transport_options={
        "visibility_timeout": 7200,
        "max_retries": 3,
        "socket_timeout": float(os.environ.get("BROKER_SOCKET_TIMEOUT", "10")),
        "socket_connect_timeout": float(os.environ.get("BROKER_SOCKET_CONNECT_TIMEOUT", "10")),
        "retry_policy": {"max_retries": 3, "interval_start": 0, "interval_step": 0.5},
    },
    result_backend_transport_options={
        "socket_timeout": float(os.environ.get("BROKER_SOCKET_TIMEOUT", "10")),
        "socket_connect_timeout": float(os.environ.get("BROKER_SOCKET_CONNECT_TIMEOUT", "10")),
    },
    broker_heartbeat=30,
    worker_cancel_long_running_tasks_on_connection_loss=True,
)

_engine: Engine | None = None


def _get_engine() -> Engine:
    """Dedicated engine for maintenance queries — never shared with task code."""
    global _engine
    if _engine is None:
        _engine = create_engine(SYNC_DATABASE_URL, pool_pre_ping=True, pool_size=2, max_overflow=1)
    return _engine


def _heartbeat_alive(celery_task_id: str) -> bool:
    """
    True when the stage owning this task id is still beating (P4).

    A Redis failure returns ``False`` and relies on the (generously derived) age
    threshold instead: refusing to sweep because a cache is down would let
    orphaned jobs pile up forever.
    """
    try:
        import redis

        client = redis.from_url(
            os.environ.get("REDIS_URL", "redis://localhost:6379/0"),
            decode_responses=True,
            socket_timeout=2.0,
            socket_connect_timeout=2.0,
        )
        return bool(client.exists(f"{HEARTBEAT_KEY_PREFIX}{celery_task_id}"))
    except Exception as exc:
        log.warning(
            "maintenance.sweep.heartbeat_unavailable",
            celery_task_id=celery_task_id,
            error=str(exc),
            action="falling back to the age threshold alone",
        )
        return False


@app.task(name=SWEEP_STUCK_JOBS_TASK, ignore_result=True)
def sweep_stuck_jobs(stuck_seconds: int | None = None) -> dict[str, int]:
    """
    Fail stale jobs and close the rabbit holes they belonged to.

    Every stage writes a terminal job status, so a row still ``running`` after
    ``STUCK_JOB_SECONDS`` means its worker vanished without emitting
    ``worker_lost`` (hard kill, OOM, machine loss).

    Fixes over the original (P1, P4):

    * the threshold is derived from the configured stage time limits, not a
      hardcoded 60 minutes that was shorter than one legitimate extraction;
    * the rows are locked with ``FOR UPDATE SKIP LOCKED`` and re-checked in the
      same transaction, so a completion that landed between the read and the
      write is never overwritten;
    * a fresh stage heartbeat vetoes the sweep, so a slow-but-alive stage is not
      failed out from under itself;
    * holes are reconciled by *job* state, not only by ``status = 'running'``
      with a live job — the job row is often already ``failed`` by the time the
      hole needs closing, which is exactly the case the old sweeper missed.

    Idempotent: it only ever moves rows out of a non-terminal state.
    """
    threshold = int(STUCK_JOB_SECONDS if stuck_seconds is None else stuck_seconds)
    now = datetime.now(UTC)
    swept = 0
    holes_failed = 0
    heartbeats_seen = 0

    try:
        with _get_engine().begin() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT id, celery_task_id, rabbit_hole_id, job_type, status
                    FROM jobs
                    WHERE status IN ('pending', 'running')
                      AND celery_task_id IS NOT NULL
                      AND COALESCE(started_at, created_at) < NOW() - make_interval(secs => :secs)
                    ORDER BY COALESCE(started_at, created_at)
                    FOR UPDATE SKIP LOCKED
                    """
                ),
                {"secs": threshold},
            ).all()

            for row in rows:
                task_id = str(row.celery_task_id)
                if _heartbeat_alive(task_id):
                    heartbeats_seen += 1
                    log.info(
                        "maintenance.sweep.skipped_live_heartbeat",
                        celery_task_id=task_id,
                        rabbit_hole_id=str(row.rabbit_hole_id) if row.rabbit_hole_id else None,
                    )
                    continue
                reason = (
                    f"stuck in '{row.status}' for over {threshold}s "
                    f"(swept at {now.isoformat()}, heartbeat absent)"
                )
                # Compare-and-set inside the locked transaction: only a row that
                # is *still* non-terminal is failed.
                updated = conn.execute(
                    text(
                        """
                        UPDATE jobs
                           SET status = 'failed',
                               error_message = :reason,
                               completed_at = NOW()
                         WHERE id = :job_id
                           AND status IN ('pending', 'running')
                        RETURNING id
                        """
                    ),
                    {"reason": reason, "job_id": row.id},
                ).first()
                if updated is None:
                    log.info(
                        "maintenance.sweep.lost_race",
                        celery_task_id=task_id,
                        action="job finished between select and update; left alone",
                    )
                    continue
                swept += 1
                log.warning(
                    "maintenance.sweep.job_failed",
                    celery_task_id=task_id,
                    rabbit_hole_id=str(row.rabbit_hole_id) if row.rabbit_hole_id else None,
                    job_type=row.job_type,
                    threshold_seconds=threshold,
                )
                if row.rabbit_hole_id and _reconcile_hole_in_tx(conn, str(row.rabbit_hole_id)):
                    holes_failed += 1
    except Exception as exc:
        log.error("maintenance.sweep.failed", error=str(exc), error_type=type(exc).__name__)
        return {"swept": swept, "holes_failed": holes_failed, "reconciled": 0}

    reconciled = 0
    try:
        reconciled = reconcile_orphan_holes(threshold)
    except Exception as exc:
        log.error(
            "maintenance.sweep.reconcile_failed",
            error=str(exc),
            error_type=type(exc).__name__,
        )

    if not swept and not reconciled:
        log.info(
            "maintenance.sweep.clean",
            checked_at=now.isoformat(),
            threshold_seconds=threshold,
            heartbeats_seen=heartbeats_seen,
        )
    log.warning(
        "maintenance.sweep.done",
        swept=swept,
        holes_failed=holes_failed,
        reconciled=reconciled,
        threshold_seconds=threshold,
        heartbeats_seen=heartbeats_seen,
    )
    return {
        "swept": swept,
        "holes_failed": holes_failed,
        "reconciled": reconciled,
        "heartbeats_seen": heartbeats_seen,
    }


def _reconcile_hole_in_tx(conn: Any, rabbit_hole_id: str) -> bool:
    """
    Close a hole whose last live job just died, inside the caller's transaction.

    Only when no non-terminal job remains — otherwise one dead crawl would fail a
    hole whose other branches are still working. The terminal-state guard is in
    the SQL, so a hole that completed in the meantime is left alone.
    """
    remaining = conn.execute(
        text(
            """
            SELECT count(*) AS live
            FROM jobs
            WHERE rabbit_hole_id = CAST(:rhid AS uuid)
              AND status NOT IN ('completed', 'failed')
            """
        ),
        {"rhid": rabbit_hole_id},
    ).first()
    if remaining is not None and int(remaining.live or 0) > 0:
        return False
    row = conn.execute(
        text(
            """
            UPDATE rabbit_holes
               SET status = 'failed',
                   updated_at = NOW()
             WHERE id = CAST(:rhid AS uuid)
               AND status NOT IN ('completed', 'failed')
            RETURNING id
            """
        ),
        {"rhid": rabbit_hole_id},
    ).first()
    if row is None:
        return False
    log.warning(
        "maintenance.sweep.hole_failed",
        rabbit_hole_id=rabbit_hole_id,
        action="no live jobs remain",
    )
    return True


def reconcile_orphan_holes(stuck_seconds: int | None = None) -> int:
    """
    Close holes that are live but have nothing live left to run them (P1).

    This is the recovery path for a hard kill: the orchestrator's job row was
    already marked failed (so the hole is not "running with a live job"), and the
    old sweeper — which only selected ``rabbit_holes.status = 'running'`` *and*
    a live job — could never see it. Selecting on the absence of live jobs
    instead of on their presence closes that hole.

    Restricted to holes that are ``running`` and *have* job rows, so a freshly
    created ``pending`` hole that has not been dispatched yet is never failed by
    a sweep that happens to run first.
    """
    threshold = int(STUCK_JOB_SECONDS if stuck_seconds is None else stuck_seconds)
    closed = 0
    with _get_engine().begin() as conn:
        rows = conn.execute(
            text(
                """
                SELECT rh.id AS id
                FROM rabbit_holes rh
                WHERE rh.status = 'running'
                  AND rh.updated_at < NOW() - make_interval(secs => :secs)
                  AND EXISTS (
                        SELECT 1 FROM jobs j WHERE j.rabbit_hole_id = rh.id
                  )
                  AND NOT EXISTS (
                        SELECT 1 FROM jobs j
                        WHERE j.rabbit_hole_id = rh.id
                          AND j.status NOT IN ('completed', 'failed')
                  )
                ORDER BY rh.updated_at
                FOR UPDATE OF rh SKIP LOCKED
                """
            ),
            {"secs": threshold},
        ).all()

        for row in rows:
            updated = conn.execute(
                text(
                    """
                    UPDATE rabbit_holes
                       SET status = 'failed',
                           updated_at = NOW()
                     WHERE id = :rhid
                       AND status NOT IN ('completed', 'failed')
                    RETURNING id
                    """
                ),
                {"rhid": row.id},
            ).first()
            if updated is not None:
                closed += 1
                log.warning(
                    "maintenance.reconcile.hole_closed",
                    rabbit_hole_id=str(row.id),
                    reason="non-terminal hole with no non-terminal jobs",
                    threshold_seconds=threshold,
                )
    return closed


def _hole_has_no_running_jobs(rabbit_hole_id: str) -> bool:
    """True when nothing else is still running for this hole."""
    try:
        with _get_engine().begin() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT count(*) AS remaining
                    FROM jobs
                    WHERE rabbit_hole_id = CAST(:rhid AS uuid)
                      AND status NOT IN ('completed', 'failed')
                    """
                ),
                {"rhid": rabbit_hole_id},
            ).first()
    except Exception as exc:
        log.error(
            "maintenance.sweep.hole_check_failed", rabbit_hole_id=rabbit_hole_id, error=str(exc)
        )
        return False
    return bool(row is not None and int(row.remaining or 0) == 0)


@worker_ready.connect
def on_ready(sender: Any, **kwargs: Any) -> None:
    log.info("celery.worker.ready", hostname=getattr(sender, "hostname", "unknown"))
    _start_worker_metrics(sender)


def _start_worker_metrics(sender: Any = None) -> bool:
    """
    Serve the worker's Prometheus metrics on ``WORKER_METRICS_PORT`` (default 9101).

    Called from ``worker_ready``, which fires **once, in the parent process**,
    after the prefork pool is up. That placement is the whole design:

    * a ``@worker_init``/import-time hook would run in every child as well, and
      five processes each trying to bind 9101 means four of them log a bind
      error;
    * a per-child counter would be invisible to the parent and to any other
      child, so with ``--concurrency 4`` a scrape would report one quarter of the
      work (and a different quarter each time);
    * the parent is the one long-lived process, and in
      ``PROMETHEUS_MULTIPROC_DIR`` mode the files it writes are the same ones the
      children write to, so the scrape merges all of them.

    Guarded end to end: a missing ``prometheus_client`` or a port already in use
    degrades to "no metrics", never to "worker refuses to start".
    """
    try:
        from workers.metrics_server import start_metrics_server
    except Exception:  # pragma: no cover - import guard
        log.warning(
            "celery.metrics_unavailable",
            reason="workers.metrics_server could not be imported; /metrics will not be served",
            exc_info=True,
        )
        return False

    try:
        started = start_metrics_server()
    except Exception:  # pragma: no cover - start_metrics_server is itself guarded
        log.exception("celery.metrics_start_failed")
        return False

    if started:
        log.info(
            "celery.metrics_serving",
            hostname=getattr(sender, "hostname", "unknown"),
            port=os.environ.get("WORKER_METRICS_PORT", "9101"),
            multiprocess_dir=os.environ.get("PROMETHEUS_MULTIPROC_DIR") or None,
        )
    else:
        log.warning(
            "celery.metrics_not_serving",
            hostname=getattr(sender, "hostname", "unknown"),
            action="worker continues; worker-side dashboard panels will stay empty",
        )
    return started


def _hole_id_from_task_kwargs(task_name: str, kwargs: dict[str, Any] | None) -> str | None:
    """The rabbit hole a failed pipeline task was working on, if any."""
    if not task_name.startswith("workers.pipeline."):
        return None
    value = (kwargs or {}).get("rabbit_hole_id")
    return str(value) if value else None


@task_failure.connect
def on_task_failure(
    sender: Any = None,
    task_id: str | None = None,
    exception: BaseException | None = None,
    kwargs: dict[str, Any] | None = None,
    **extra: Any,
) -> None:
    """
    Terminal task failure — including a *lost worker* and a hard time limit.

    Celery has no ``worker_lost`` signal: when a pool child dies billiard reports
    it to the parent, which re-raises it as :class:`~celery.exceptions.WorkerLostError`
    through this ``task_failure`` signal. ``TimeLimitExceeded`` arrives here too,
    so a hard-killed task no longer leaves its job row in ``running`` forever.

    P5: when ``task_reject_on_worker_lost`` is set, the message was *requeued* —
    the task is still in flight, so a ``WorkerLostError`` records a retry and
    leaves the job ``running`` instead of reporting a live retry as failed.

    P1: for an orchestrator task the rabbit hole is closed here as well. The
    dispatcher's ``link_error`` covers a soft failure; this signal covers the
    cases where the errback itself never ran, and it is the last point before the
    sweeper's reconciliation.
    """
    name = getattr(sender, "name", "unknown")
    exc = exception if exception is not None else RuntimeError("unknown task failure")
    is_lost = isinstance(exc, WorkerLostError)
    is_timeout = isinstance(exc, TimeLimitExceeded)
    reject_on_lost = bool(getattr(app.conf, "task_reject_on_worker_lost", False))

    if not task_id:
        log.error(
            "celery.task_failure.without_task_id",
            task=name,
            error=str(exc),
            error_type=type(exc).__name__,
            worker_lost=is_lost,
            time_limit_exceeded=is_timeout,
        )
        return

    if is_lost:
        reason = f"worker lost while running {name}: {exc}"
    elif is_timeout:
        reason = f"hard time limit exceeded for {name}: {exc}"
    else:
        reason = f"{name} failed: {exc}"

    hole_id = _hole_id_from_task_kwargs(name, kwargs)

    if is_lost and reject_on_lost:
        # The broker has (or will have) the message again: this is a retry, not a
        # failure. Recording it as failed is what made a live retry look dead.
        try:
            from workers.utils.db import record_job_retry

            record_job_retry(str(task_id), reason)
        except Exception as db_exc:
            log.error(
                "celery.task_failure.retry_record_failed",
                task=name,
                task_id=str(task_id),
                error=str(db_exc),
            )
        log.warning(
            "celery.task_retry.requeued",
            task=name,
            task_id=str(task_id),
            rabbit_hole_id=hole_id,
            error=str(exc),
            error_type=type(exc).__name__,
            action="message requeued by task_reject_on_worker_lost; job left running",
        )
        return

    try:
        update_job_status(str(task_id), "failed", reason)
    except Exception as db_exc:
        log.error(
            "celery.task_failure.job_update_failed",
            task=name,
            task_id=str(task_id),
            error=str(db_exc),
            original_error=reason,
        )

    if hole_id:
        try:
            closed = set_rabbit_hole_status(hole_id, "failed")
        except Exception as db_exc:
            log.error(
                "celery.task_failure.hole_update_failed",
                task=name,
                task_id=str(task_id),
                rabbit_hole_id=hole_id,
                error=str(db_exc),
            )
        else:
            log.warning(
                "celery.task_failure.hole_failed",
                task=name,
                task_id=str(task_id),
                rabbit_hole_id=hole_id,
                applied=closed,
                stage="pipeline",
                error=reason,
            )

    log.error(
        "celery.task_failure",
        task=name,
        task_id=str(task_id),
        rabbit_hole_id=hole_id,
        error=str(exc),
        error_type=type(exc).__name__,
        worker_lost=is_lost,
        time_limit_exceeded=is_timeout,
        at=datetime.now(UTC).isoformat(),
        action="job marked failed",
    )
