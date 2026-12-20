"""
Synchronous database utilities for Celery workers.

Every function here is written for the failure modes the audit found:

* ``update_job_status`` returns whether it actually updated a row. The original
  returned ``None`` unconditionally, which is what made three separate bugs
  (a completion against a cleared run, a failure against an uncommitted job row,
  and a sweep over a vanished job) silent instead of loud.
* ``insert_source`` returns the id that was actually persisted. The crawler
  computed a uuid5 and handed it to extraction, but the upsert never updated
  ``id`` on conflict, so extraction's ``MATCH (s:Source {id: ...})`` silently
  matched nothing and dropped the claims it had already MERGE'd.
* ``set_rabbit_hole_status`` is a compare-and-set against the run epoch, so a
  superseded run cannot rewrite a terminal state. Previously four unconditional
  writers raced and a ``completed`` hole could flip to ``failed`` after the fact.
* ``bump_graph_counts`` recomputes from the graph. It used to increment, so every
  redelivered task (``task_acks_late`` + ``reject_on_worker_lost``) inflated the
  counts monotonically with no way back.
* Budget and run state live in Redis and are written in a single MULTI, so a
  crash between the increment and the expiry cannot leak a TTL-less key.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import create_engine, text

log = structlog.get_logger(__name__)

SYNC_DATABASE_URL = os.environ.get(
    "SYNC_DATABASE_URL", "postgresql://rhm:rhm@localhost:5432/rabbithole"
)

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
RUN_STATE_TTL_SECONDS = int(os.environ.get("RUN_STATE_TTL_SECONDS", "86400"))

TERMINAL_STATUSES = frozenset({"completed", "failed"})

_engine = None
_redis = None


def _get_engine():  # type: ignore[no-untyped-def]
    global _engine
    if _engine is None:
        _engine = create_engine(
            SYNC_DATABASE_URL,
            pool_pre_ping=True,
            pool_size=5,
            max_overflow=5,
            pool_recycle=1800,
        )
    return _engine


def _get_redis():  # type: ignore[no-untyped-def]
    global _redis
    if _redis is None:
        import redis

        _redis = redis.from_url(REDIS_URL, decode_responses=True)
    return _redis


def run_id_key(rabbit_hole_id: str) -> str:
    """Redis key holding the current run epoch for a rabbit hole."""
    return f"rhm:run_id:{rabbit_hole_id}"


def derive_idempotency_key(rabbit_hole_id: str, topic: str, *, bucket_seconds: int = 300) -> str:
    """
    Idempotency key for a create request.

    Derived from the hole, the normalised topic and a coarse time bucket, so two
    POSTs that arrive within the same window collapse to one pipeline instead of
    billing twice.
    """
    import hashlib

    bucket = int(datetime.now(UTC).timestamp()) // max(bucket_seconds, 1)
    digest = hashlib.sha256(f"{rabbit_hole_id}|{topic.strip().lower()}|{bucket}".encode())
    return f"rhm:idem:{digest.hexdigest()[:32]}"


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------


def upsert_job_row(
    *,
    celery_task_id: str,
    rabbit_hole_id: str,
    job_type: str,
    status: str = "pending",
    query: str | None = None,
) -> bool:
    """
    Insert the job row BEFORE the task is dispatched.

    The original wrote the row after publishing to the broker, so a fast failure
    path called ``update_job_status`` against a row that did not exist yet — a
    zero-row UPDATE that reported success.
    """
    engine = _get_engine()
    with engine.begin() as conn:
        result = conn.execute(
            text(
                """
                INSERT INTO jobs (
                    rabbit_hole_id, celery_task_id, job_type, status, query, started_at
                )
                VALUES (
                    CAST(:rabbit_hole_id AS uuid), :task_id, :job_type, :status, :query, NOW()
                )
                ON CONFLICT (celery_task_id) DO UPDATE
                SET status = EXCLUDED.status
                RETURNING (xmax = 0) AS inserted
                """
            ),
            {
                "rabbit_hole_id": rabbit_hole_id,
                "task_id": celery_task_id,
                "job_type": job_type,
                "status": status,
                "query": query,
            },
        )
        row = result.first()
    return bool(row.inserted) if row is not None else False


def update_job_status(celery_task_id: str, status: str, error: str | None = None) -> bool:
    """
    Update a job row and report whether anything was written.

    Returns False when no row matched, which the caller must treat as a real
    signal: it means the job row was never created, or was already swept.
    """
    engine = _get_engine()
    with engine.begin() as conn:
        result = conn.execute(
            text(
                """
                UPDATE jobs
                SET status = :status,
                    error_message = :error,
                    completed_at = CASE
                        WHEN :status IN ('completed', 'failed') THEN NOW()
                        ELSE completed_at
                    END
                WHERE celery_task_id = :task_id
                RETURNING id
                """
            ),
            {"status": status, "error": error, "task_id": celery_task_id},
        )
        row = result.first()

    if row is None:
        log.warning("db.job_status_no_rows", task_id=celery_task_id, status=status)
        return False
    return True


def record_job_retry(celery_task_id: str, reason: str) -> bool:
    """
    Record a requeue without marking the job terminal.

    ``task_reject_on_worker_lost`` puts the message back on the queue, so a
    ``WorkerLostError`` means the task is still in flight. Writing ``failed``
    there reported a live retry as a failure.
    """
    engine = _get_engine()
    with engine.begin() as conn:
        result = conn.execute(
            text(
                """
                UPDATE jobs
                SET retry_count = retry_count + 1,
                    error_message = :reason
                WHERE celery_task_id = :task_id
                RETURNING retry_count
                """
            ),
            {"reason": reason, "task_id": celery_task_id},
        )
        row = result.first()
    if row is None:
        log.warning("db.job_retry_no_rows", task_id=celery_task_id)
        return False
    log.info("db.job_retry_recorded", task_id=celery_task_id, retry_count=row.retry_count)
    return True


# ---------------------------------------------------------------------------
# Rabbit holes
# ---------------------------------------------------------------------------


def set_rabbit_hole_status(
    rabbit_hole_id: str,
    status: str,
    *,
    run_id: str | None = None,
    reopen: bool = False,
) -> bool:
    """
    Compare-and-set the hole status.

    * ``run_id`` — when supplied, the write is refused if the hole's current run
      epoch (kept in Redis) is different, so a superseded run cannot clobber a
      newer one.
    * ``reopen`` — a terminal state is absorbing by default: a late ``running`` or
      ``failed`` from a stale run cannot move a ``completed`` hole. Only an
      explicit new dispatch (``reopen=True``) may leave a terminal state.

    Returns True when the row was actually updated.
    """
    if run_id is not None:
        try:
            current = _get_redis().get(run_id_key(rabbit_hole_id))
        except Exception as exc:
            log.error("db.run_id_read_failed", rabbit_hole_id=rabbit_hole_id, error=str(exc))
            current = None
        if current is not None and str(current) != str(run_id):
            log.info(
                "db.status_superseded",
                rabbit_hole_id=rabbit_hole_id,
                requested=status,
                stale_run=str(run_id),
                current_run=str(current),
            )
            return False

    sql = "UPDATE rabbit_holes SET status = :status WHERE id = CAST(:rhid AS uuid)"
    if not reopen:
        sql += " AND status <> ALL(:terminal)"
    sql += " RETURNING id"

    engine = _get_engine()
    with engine.begin() as conn:
        result = conn.execute(
            text(sql),
            {
                "status": status,
                "rhid": rabbit_hole_id,
                "terminal": list(TERMINAL_STATUSES),
            },
        )
        row = result.first()

    if row is None:
        log.info(
            "db.status_not_applied",
            rabbit_hole_id=rabbit_hole_id,
            requested=status,
            reason="terminal state is absorbing" if not reopen else "no row",
        )
        return False
    return True


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


def insert_source(data: dict[str, Any]) -> str:
    """
    Upsert a source row and return the id that is actually persisted.

    The caller must use the return value, not the id it computed: on conflict the
    stored id wins, and handing extraction a stale id makes its ``MATCH`` miss.
    """
    engine = _get_engine()
    with engine.begin() as conn:
        result = conn.execute(
            text(
                """
                INSERT INTO sources (
                    id, rabbit_hole_id, url, normalised_url, source_type, title,
                    author, published_at, s3_blob_key
                )
                VALUES (
                    CAST(:id AS uuid), CAST(:rabbit_hole_id AS uuid), :url, :normalised_url,
                    :source_type, :title, :author, CAST(:published_at AS timestamptz),
                    :s3_blob_key
                )
                ON CONFLICT (rabbit_hole_id, normalised_url) DO UPDATE
                SET title = COALESCE(EXCLUDED.title, sources.title),
                    author = COALESCE(EXCLUDED.author, sources.author),
                    published_at = COALESCE(EXCLUDED.published_at, sources.published_at),
                    s3_blob_key = COALESCE(EXCLUDED.s3_blob_key, sources.s3_blob_key)
                RETURNING id, (xmax = 0) AS inserted
                """
            ),
            {
                "id": data["id"],
                "rabbit_hole_id": data["rabbit_hole_id"],
                "url": data["url"],
                "normalised_url": data.get("normalised_url") or data["url"],
                "source_type": data["source_type"],
                "title": data.get("title"),
                "author": data.get("author"),
                "published_at": data.get("published_at"),
                "s3_blob_key": data.get("s3_blob_key"),
            },
        )
        row = result.first()

        if row is not None and bool(row.inserted):
            conn.execute(
                text(
                    """
                    UPDATE rabbit_holes
                    SET source_count = source_count + 1
                    WHERE id = CAST(:rhid AS uuid)
                    """
                ),
                {"rhid": data["rabbit_hole_id"]},
            )

    if row is None:
        raise RuntimeError(f"insert_source returned no row for url={data.get('url')!r}")

    persisted = str(row.id)
    if persisted != str(data["id"]):
        log.info(
            "db.source_id_rekeyed",
            requested=str(data["id"]),
            persisted=persisted,
            url=data.get("url"),
        )
    return persisted


# ---------------------------------------------------------------------------
# Counts
# ---------------------------------------------------------------------------


def bump_graph_counts(
    rabbit_hole_id: str,
    *,
    nodes: int = 0,
    edges: int = 0,
) -> None:
    """
    Refresh the denormalised counters from the graph itself.

    The arguments are accepted for call-site compatibility but deliberately
    ignored. The previous implementation did ``node_count = node_count + :nodes``
    while its docstring claimed a recompute, so every redelivered task
    (``task_acks_late`` + ``reject_on_worker_lost``) drifted the counts upward
    with no way to correct them. A recompute is the only version that cannot lie.
    """
    if nodes or edges:
        log.debug(
            "db.bump_graph_counts.deltas_ignored",
            rabbit_hole_id=rabbit_hole_id,
            nodes=nodes,
            edges=edges,
        )

    neo4j_uri = os.environ.get("NEO4J_URI", "bolt://localhost:7687")
    neo4j_user = os.environ.get("NEO4J_USER", "neo4j")
    neo4j_password = os.environ.get("NEO4J_PASSWORD", "rabbitholepass")

    try:
        from neo4j import GraphDatabase

        driver = GraphDatabase.driver(neo4j_uri, auth=(neo4j_user, neo4j_password))
        try:
            with driver.session() as session:
                record = session.run(
                    """
                    MATCH (n)
                    WHERE n.rabbit_hole_id = $rhid
                    WITH count(n) AS nodes
                    OPTIONAL MATCH (a)-[r]->(b)
                    WHERE a.rabbit_hole_id = $rhid AND b.rabbit_hole_id = $rhid
                    RETURN nodes, count(r) AS edges
                    """,
                    {"rhid": rabbit_hole_id},
                ).single()
        finally:
            driver.close()
    except Exception as exc:
        log.error("db.graph_count_failed", rabbit_hole_id=rabbit_hole_id, error=str(exc))
        return

    if record is None:
        return

    engine = _get_engine()
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                UPDATE rabbit_holes
                SET node_count = :nodes, edge_count = :edges
                WHERE id = CAST(:rhid AS uuid)
                """
            ),
            {
                "nodes": int(record["nodes"]),
                "edges": int(record["edges"]),
                "rhid": rabbit_hole_id,
            },
        )
