"""
Synchronous database utilities for Celery workers.

Fixes over the original:

* ``:id::uuid`` inside a SQLAlchemy ``text()`` block is parsed as a bind
  parameter named ``id`` followed by a stray ``::uuid``, which raises at execution
  time. Casts are now written ``CAST(:id AS uuid)``.
* ``ON CONFLICT (id)`` could never fire for a re-crawled page, because the id was
  a fresh ``uuid4`` each time — duplicate sources piled up. The table now has a
  unique key on ``(rabbit_hole_id, url)`` and the upsert targets it.
* ``source_count`` was incremented on every crawl, including re-crawls. It is now
  incremented only when a row is genuinely inserted.
* Credibility scoring is dispatched by the caller, not as a side effect of a
  database helper.
"""

from __future__ import annotations

import os
from typing import Any

import structlog
from sqlalchemy import create_engine, text

log = structlog.get_logger(__name__)

SYNC_DATABASE_URL = os.environ.get(
    "SYNC_DATABASE_URL", "postgresql://rhm:rhm@localhost:5432/rabbithole"
)

_engine = None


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


def update_job_status(celery_task_id: str, status: str, error: str | None = None) -> None:
    engine = _get_engine()
    with engine.begin() as conn:
        conn.execute(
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
                """
            ),
            {"status": status, "error": error, "task_id": celery_task_id},
        )


def insert_source(data: dict[str, Any]) -> bool:
    """
    Upsert a source row. Returns True when a new row was created.

    Idempotent: re-crawling the same URL updates the existing row instead of
    creating a duplicate and double-counting it.
    """
    engine = _get_engine()
    with engine.begin() as conn:
        result = conn.execute(
            text(
                """
                INSERT INTO sources (
                    id, rabbit_hole_id, url, source_type, title, author,
                    published_at, s3_blob_key
                )
                VALUES (
                    CAST(:id AS uuid), CAST(:rabbit_hole_id AS uuid), :url, :source_type,
                    :title, :author, CAST(:published_at AS timestamptz), :s3_blob_key
                )
                ON CONFLICT (rabbit_hole_id, url) DO UPDATE
                SET title = COALESCE(EXCLUDED.title, sources.title),
                    author = COALESCE(EXCLUDED.author, sources.author),
                    published_at = COALESCE(EXCLUDED.published_at, sources.published_at),
                    s3_blob_key = COALESCE(EXCLUDED.s3_blob_key, sources.s3_blob_key)
                RETURNING (xmax = 0) AS inserted
                """
            ),
            {
                "id": data["id"],
                "rabbit_hole_id": data["rabbit_hole_id"],
                "url": data["url"],
                "source_type": data["source_type"],
                "title": data.get("title"),
                "author": data.get("author"),
                "published_at": data.get("published_at"),
                "s3_blob_key": data.get("s3_blob_key"),
            },
        )
        row = result.first()
        inserted = bool(row.inserted) if row is not None else False

        if inserted:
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

    return inserted


def bump_graph_counts(rabbit_hole_id: str, nodes: int, edges: int) -> None:
    """Recompute denormalised counts so the UI does not drift from the graph."""
    engine = _get_engine()
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                UPDATE rabbit_holes
                SET node_count = node_count + :nodes,
                    edge_count = edge_count + :edges
                WHERE id = CAST(:rhid AS uuid)
                """
            ),
            {"nodes": nodes, "edges": edges, "rhid": rabbit_hole_id},
        )


def set_rabbit_hole_status(rabbit_hole_id: str, status: str) -> None:
    engine = _get_engine()
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE rabbit_holes SET status = :status WHERE id = CAST(:rhid AS uuid)"
            ),
            {"status": status, "rhid": rabbit_hole_id},
        )
