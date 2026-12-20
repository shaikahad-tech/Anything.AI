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
* **Retry policy per queue** lives in ``task_annotations`` — one place, keyed by
  the same task names the API dispatches by.
* **No job left ``running``.** A lost worker or a hard time limit surfaces as a
  terminal failure in ``on_task_failure`` (Celery has no ``worker_lost`` signal;
  billiard's child death arrives as ``WorkerLostError`` through ``task_failure``)
  and that handler marks the job failed. ``sweep_stuck_jobs`` (beat, every 15
  minutes) closes anything that has been ``running`` for longer than
  ``STUCK_JOB_MINUTES`` and fails the rabbit hole if that was its last live job.
* **``broker_connection_retry_on_startup=True``** so a worker that starts before
  Redis is up retries instead of exiting.
* Every task that can be retried is written to be idempotent at the stage level
  (deterministic source/claim ids, ``MERGE`` in Neo4j, ``CHECKED`` edges for
  adjudicated pairs), which is what makes ``acks_late`` + ``reject_on_worker_lost``
  safe: a redelivered task rewrites the same rows instead of duplicating them.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any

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

# A job that has been "running" for longer than this is considered orphaned.
STUCK_JOB_MINUTES = int(os.environ.get("STUCK_JOB_MINUTES", "60"))
SWEEP_INTERVAL_SECONDS = int(os.environ.get("SWEEP_INTERVAL_SECONDS", "900"))

SWEEP_STUCK_JOBS_TASK = "workers.maintenance.sweep_stuck_jobs"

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
    result_expires=3600,
    # --- retry policy, per task ---------------------------------------------
    # retry_backoff + retry_jitter spread a thundering herd of crawls that all
    # hit the same rate limit; max_retries caps the cost of a permanently broken
    # source. Every task listed here is idempotent on retry (see module docstring).
    task_annotations={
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
        # Orchestration tasks are cheap (they enqueue work, they do not do it),
        # and they must never be retried blindly — a retried orchestrator would
        # expand and crawl twice. Celery annotations match exact task names or
        # '*', not globs, so every pipeline task is listed.
        **{name: dict(_ORCHESTRATOR_ANNOTATION) for name in PIPELINE_TASK_NAMES},
        "workers.maintenance.sweep_stuck_jobs": {
            "soft_time_limit": 120,
            "time_limit": 180,
            "max_retries": 0,
        },
    },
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
    broker_transport_options={"visibility_timeout": 3600, "max_retries": 3},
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


@app.task(name=SWEEP_STUCK_JOBS_TASK, ignore_result=True)
def sweep_stuck_jobs() -> dict[str, int]:
    """
    Close jobs that have been ``running`` for longer than ``STUCK_JOB_MINUTES``.

    Every stage writes a terminal job status, so a row still ``running`` after an
    hour means its worker vanished without emitting ``worker_lost`` (hard kill,
    OOM, machine loss). The row is failed with an explicit reason, and the rabbit
    hole is failed too *only* when that job was its last live one — otherwise a
    single dead crawl would fail a hole whose other branches are still working.

    Idempotent: it only ever moves rows out of ``running``.
    """
    now = datetime.now(UTC)
    swept = 0
    holes_failed = 0
    try:
        with _get_engine().begin() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT celery_task_id, rabbit_hole_id, job_type
                    FROM jobs
                    WHERE status = 'running'
                      AND celery_task_id IS NOT NULL
                      AND COALESCE(started_at, created_at) < NOW() - make_interval(mins => :mins)
                    """
                ),
                {"mins": STUCK_JOB_MINUTES},
            ).all()
    except Exception as exc:
        log.error("maintenance.sweep.failed", error=str(exc), error_type=type(exc).__name__)
        return {"swept": 0, "holes_failed": 0}

    if not rows:
        log.info(
            "maintenance.sweep.clean",
            checked_at=now.isoformat(),
            threshold_minutes=STUCK_JOB_MINUTES,
        )
        return {"swept": 0, "holes_failed": 0}

    for row in rows:
        reason = (
            f"stuck in 'running' for over {STUCK_JOB_MINUTES} minutes (swept at {now.isoformat()})"
        )
        try:
            update_job_status(str(row.celery_task_id), "failed", reason)
            swept += 1
        except Exception as exc:
            log.error(
                "maintenance.sweep.job_update_failed",
                celery_task_id=str(row.celery_task_id),
                error=str(exc),
            )
            continue

        rabbit_hole_id = str(row.rabbit_hole_id) if row.rabbit_hole_id else None
        if rabbit_hole_id and _hole_has_no_running_jobs(rabbit_hole_id):
            try:
                set_rabbit_hole_status(rabbit_hole_id, "failed")
                holes_failed += 1
            except Exception as exc:
                log.error(
                    "maintenance.sweep.hole_update_failed",
                    rabbit_hole_id=rabbit_hole_id,
                    error=str(exc),
                )
        log.warning(
            "maintenance.sweep.job_failed",
            celery_task_id=str(row.celery_task_id),
            rabbit_hole_id=rabbit_hole_id,
            job_type=row.job_type,
            threshold_minutes=STUCK_JOB_MINUTES,
        )

    log.warning(
        "maintenance.sweep.done",
        swept=swept,
        holes_failed=holes_failed,
        threshold_minutes=STUCK_JOB_MINUTES,
    )
    return {"swept": swept, "holes_failed": holes_failed}


def _hole_has_no_running_jobs(rabbit_hole_id: str) -> bool:
    """True when nothing else is still running for this hole."""
    try:
        with _get_engine().begin() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT count(*) AS remaining
                    FROM jobs
                    WHERE rabbit_hole_id = CAST(:rhid AS uuid) AND status = 'running'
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


@task_failure.connect
def on_task_failure(
    sender: Any = None,
    task_id: str | None = None,
    exception: BaseException | None = None,
    **kwargs: Any,
) -> None:
    """
    Terminal task failure — including a *lost worker* and a hard time limit.

    Celery has no ``worker_lost`` signal: when a pool child dies billiard reports
    it to the parent, which re-raises it as :class:`~celery.exceptions.WorkerLostError`
    through this ``task_failure`` signal (and requeues the message instead, when
    ``task_reject_on_worker_lost`` is set, in which case the task really is still
    in flight and must not be marked failed). ``TimeLimitExceeded`` arrives here
    too, so a hard-killed task no longer leaves its job row in ``running``
    forever — which is what used to happen for every crawl that hit the limit.

    Only the task id is available; the job row is keyed by it. When there is no
    row (crawls dispatched by ``expand_topic_task`` own none) the sweeper and the
    pipeline's own errbacks close the hole, and the event is logged here.
    """
    name = getattr(sender, "name", "unknown")
    exc = exception if exception is not None else RuntimeError("unknown task failure")
    is_lost = isinstance(exc, WorkerLostError)
    is_timeout = isinstance(exc, TimeLimitExceeded)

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
    log.error(
        "celery.task_failure",
        task=name,
        task_id=str(task_id),
        error=str(exc),
        error_type=type(exc).__name__,
        worker_lost=is_lost,
        time_limit_exceeded=is_timeout,
        at=datetime.now(UTC).isoformat(),
        action="job marked failed",
    )
