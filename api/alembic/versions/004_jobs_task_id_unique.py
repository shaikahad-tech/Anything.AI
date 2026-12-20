"""jobs.celery_task_id must be unique for the idempotent dispatch upsert.

`workers/utils/db.py::upsert_job_row` writes the job row before the task is
dispatched, using `ON CONFLICT (celery_task_id) DO UPDATE`. That clause requires a
UNIQUE index on the column; `001` created only a plain btree index, so every
dispatch raised `InvalidColumnReference`, was caught by the orchestrator's blanket
handler, and marked the rabbit hole failed with "orchestrator crashed".

`alembic check` reported no drift because the ORM and the database agreed with
each other and both disagreed with the hand-written SQL — which is exactly the
class of bug a schema diff cannot catch.

Revision ID: 004
Revises: 003
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "004"
down_revision = "003"
branch_labels = None
depends_on = None


def _has_unique_on_task_id(bind: sa.engine.Connection) -> bool:
    row = bind.execute(
        sa.text(
            """
            SELECT 1
            FROM pg_indexes
            WHERE tablename = 'jobs'
              AND indexdef ILIKE '%UNIQUE%'
              AND indexdef ILIKE '%celery_task_id%'
            LIMIT 1
            """
        )
    ).first()
    return row is not None


def upgrade() -> None:
    bind = op.get_bind()
    if _has_unique_on_task_id(bind):
        return

    # Collapse any pre-existing duplicates first: the upsert could not have run,
    # but a manual insert might have produced them. Keep the most advanced row.
    op.execute(
        """
        DELETE FROM jobs j
        USING jobs k
        WHERE j.celery_task_id IS NOT NULL
          AND j.celery_task_id = k.celery_task_id
          AND j.ctid <> k.ctid
          AND (
                CASE j.status WHEN 'completed' THEN 3 WHEN 'failed' THEN 3
                              WHEN 'running' THEN 2 ELSE 1 END
              , j.started_at NULLS LAST
              , j.id
              ) < (
                CASE k.status WHEN 'completed' THEN 3 WHEN 'failed' THEN 3
                              WHEN 'running' THEN 2 ELSE 1 END
              , k.started_at NULLS LAST
              , k.id
              )
        """
    )

    op.create_unique_constraint("uq_jobs_celery_task_id", "jobs", ["celery_task_id"])


def downgrade() -> None:
    op.drop_constraint("uq_jobs_celery_task_id", "jobs", type_="unique")
