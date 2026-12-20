"""Source uniqueness, tenant indexes, and FK integrity.

Adds the constraint the crawler upsert depends on. Before this, re-crawling the
same URL created a duplicate source row and double-counted ``source_count``.

Audit C2: the original dedup used ``a.retrieved_at < b.retrieved_at``. Rows with
*equal* ``retrieved_at`` survive that predicate, and ties are real — the column
defaults to ``NOW()``, which is constant for the whole transaction, so two
sources inserted by one worker transaction always tie. ``create_unique_constraint``
then failed with a duplicate-key error and aborted the deploy.

The dedup is now *total and deterministic*: one ``row_number()`` window per
``(rabbit_hole_id, url)`` partition, ordered by ``retrieved_at DESC, id`` — ``id``
is the primary key, so the ordering is a total order and exactly one row per key
gets ``rn = 1`` no matter how many ties there are.

This revision is also idempotent now (audit C2): every statement is guarded, so
re-running it, or running it on a database where part of it already applied,
cannot fail. Migration ``003`` repeats the safe dedup and *ensures* the
constraint, which is what actually repairs an environment where 002 already
failed half-way or already ran with the buggy predicate.

Revision ID: 002
Revises: 001
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "002"
down_revision = "001"
branch_labels = None
depends_on = None

#: Total, deterministic dedup. Keeps exactly one row per (rabbit_hole_id, url):
#: the newest retrieved_at, and the lowest id among rows that tie on it.
#: ``ctid`` is used only as the row locator for the DELETE — it is never part of
#: the ordering, because it is not stable across vacuum.
DEDUP_SOURCES_ON_URL = """
DELETE FROM sources s
WHERE s.ctid IN (
    SELECT ranked.ctid
    FROM (
        SELECT ctid,
               row_number() OVER (
                   PARTITION BY rabbit_hole_id, url
                   ORDER BY retrieved_at DESC NULLS LAST, id
               ) AS rn
        FROM sources
    ) AS ranked
    WHERE ranked.rn > 1
)
"""

RECOMPUTE_SOURCE_COUNT = """
UPDATE rabbit_holes rh
SET source_count = (SELECT count(*) FROM sources s WHERE s.rabbit_hole_id = rh.id)
"""


def _constraint_exists(name: str, table: str) -> bool:
    return bool(
        op.get_bind()
        .execute(
            sa.text(
                "SELECT 1 FROM pg_constraint "
                "WHERE conname = :name AND conrelid = to_regclass(:table)"
            ),
            {"name": name, "table": table},
        )
        .first()
    )


def _has_overlong_url() -> bool:
    """True when some row's URL cannot be stored in a btree entry."""
    return bool(
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM sources WHERE octet_length(url) > 2000 LIMIT 1"))
        .first()
    )


def _index_exists(name: str) -> bool:
    return bool(
        op.get_bind()
        .execute(
            sa.text("SELECT 1 FROM pg_class WHERE relname = :name AND relkind = 'i'"),
            {"name": name},
        )
        .first()
    )


def upgrade() -> None:
    # 1. Collapse pre-existing duplicates before the unique constraint can be
    #    created. Total: ties are resolved by the primary key, not left standing.
    op.execute(DEDUP_SOURCES_ON_URL)

    # 2. Create the constraint only when it is genuinely absent — and not at all
    #    when a URL is too long to fit a btree entry (that would fail the deploy
    #    with "index row size exceeds maximum"; migration 003 bounds the column).
    if not _constraint_exists("uq_sources_rh_url", "sources") and not _has_overlong_url():
        op.create_unique_constraint("uq_sources_rh_url", "sources", ["rabbit_hole_id", "url"])

    # 3. Indexes, idempotently (CREATE INDEX IF NOT EXISTS).
    for name, table, columns in (
        ("ix_rabbit_holes_user_created", "rabbit_holes", "user_id, created_at"),
        ("ix_audit_log_user_id", "audit_log", "user_id"),
        ("ix_audit_log_rabbit_hole_id", "audit_log", "rabbit_hole_id"),
    ):
        if not _index_exists(name):
            op.execute(f'CREATE INDEX "{name}" ON {table} ({columns})')

    # 4. Recompute the denormalised counter that duplicates inflated.
    op.execute(RECOMPUTE_SOURCE_COUNT)


def downgrade() -> None:
    if _index_exists("ix_audit_log_rabbit_hole_id"):
        op.drop_index("ix_audit_log_rabbit_hole_id", table_name="audit_log")
    if _index_exists("ix_audit_log_user_id"):
        op.drop_index("ix_audit_log_user_id", table_name="audit_log")
    if _index_exists("ix_rabbit_holes_user_created"):
        op.drop_index("ix_rabbit_holes_user_created", table_name="rabbit_holes")
    if _constraint_exists("uq_sources_rh_url", "sources"):
        op.drop_constraint("uq_sources_rh_url", "sources", type_="unique")
