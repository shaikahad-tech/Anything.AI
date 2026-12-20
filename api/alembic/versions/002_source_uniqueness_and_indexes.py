"""Source uniqueness, tenant indexes, and FK integrity.

Adds the constraint the crawler upsert depends on. Before this, re-crawling the
same URL created a duplicate source row and double-counted ``source_count``.

Revision ID: 002
Revises: 001
"""

from __future__ import annotations

from alembic import op

revision = "002"
down_revision = "001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Collapse any pre-existing duplicate (rabbit_hole_id, url) rows before the
    # unique constraint can be created.
    op.execute(
        """
        DELETE FROM sources a
        USING sources b
        WHERE a.rabbit_hole_id = b.rabbit_hole_id
          AND a.url = b.url
          AND a.retrieved_at < b.retrieved_at
        """
    )

    op.create_unique_constraint(
        "uq_sources_rh_url", "sources", ["rabbit_hole_id", "url"]
    )
    op.create_index(
        "ix_rabbit_holes_user_created", "rabbit_holes", ["user_id", "created_at"]
    )
    op.create_index("ix_audit_log_user_id", "audit_log", ["user_id"])
    op.create_index("ix_audit_log_rabbit_hole_id", "audit_log", ["rabbit_hole_id"])

    # Recompute the denormalised counter that duplicates inflated.
    op.execute(
        """
        UPDATE rabbit_holes rh
        SET source_count = (SELECT count(*) FROM sources s WHERE s.rabbit_hole_id = rh.id)
        """
    )


def downgrade() -> None:
    op.drop_index("ix_audit_log_rabbit_hole_id", table_name="audit_log")
    op.drop_index("ix_audit_log_user_id", table_name="audit_log")
    op.drop_index("ix_rabbit_holes_user_created", table_name="rabbit_holes")
    op.drop_constraint("uq_sources_rh_url", "sources", type_="unique")
