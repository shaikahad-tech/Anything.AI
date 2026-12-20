"""SQLAlchemy ORM models for PostgreSQL app-state tables.

The migration (``api/alembic/versions``) is the authority on the physical
schema; this module must describe exactly the same thing, or
``alembic autogenerate`` stays permanently dirty (audit M1). That means every
column the migration gives a ``server_default`` also carries one here, every
check constraint is declared, and the four foreign keys the ORM has always
declared for ``audit_log`` / ``billing_usage`` are named so migration 003 can
create them under the same names (audit C3).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

#: Maximum length of ``sources.normalised_url``.
#:
#: The unique index on ``(rabbit_hole_id, normalised_url)`` is a btree, and a
#: btree entry above ~2704 bytes fails the insert with "index row size exceeds
#: maximum for index row version 4". Bounding the *indexed* column at 2048 keeps
#: a safe margin; ``sources.url`` stays unbounded TEXT because it is no longer
#: indexed (audit M18).
#:
#: MUST match ``app.services.graph.MAX_URL_LENGTH`` and the
#: ``rhm_normalise_url()`` SQL function created by migration 003.
NORMALISED_URL_MAX_LENGTH = 2048

#: The statuses ``JobStatus`` can take. The DB enforces this so one bad value
#: cannot make ``JobStatus(rh.status)`` raise and 500 every ``GET /rabbitholes``
#: (audit M10).
RABBIT_HOLE_STATUSES: tuple[str, ...] = ("pending", "running", "completed", "failed")


class Base(DeclarativeBase):
    pass


def _default_normalised_url(context: Any) -> str:
    """
    Python-side default for ``sources.normalised_url``.

    Imported lazily: ``app.db`` must not import ``app.services`` at module load,
    and the normalisation rule lives in one place only (``graph.normalise_url``).
    Raw-SQL writers (the crawler) are covered by the ``sources_set_normalised_url``
    trigger instead — see migration 003.
    """
    from app.services.graph import normalise_url

    parameters = context.get_current_parameters()
    return normalise_url(parameters.get("url") or "")


class User(Base):
    __tablename__ = "users"
    # Declared explicitly rather than via column(unique=True, index=True): that
    # shorthand makes SQLAlchemy expect a *unique* index, while migration 001
    # created a unique constraint plus a plain index. The two disagreed, so
    # autogenerate reported a spurious remove/add pair forever (audit M1/M17).
    __table_args__ = (
        UniqueConstraint("clerk_user_id"),
        UniqueConstraint("email"),
        Index("ix_users_clerk_user_id", "clerk_user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    clerk_user_id: Mapped[str] = mapped_column(String(256), nullable=False)
    email: Mapped[str] = mapped_column(String(512), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    rabbit_holes: Mapped[list[RabbitHole]] = relationship(back_populates="user")


class RabbitHole(Base):
    __tablename__ = "rabbit_holes"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    topic: Mapped[str] = mapped_column(Text, nullable=False)
    depth: Mapped[int] = mapped_column(Integer, default=2, server_default=text("2"))
    source_types: Mapped[list[str]] = mapped_column(
        JSON, default=list, server_default=text("'[]'::json")
    )
    status: Mapped[str] = mapped_column(
        String(32),
        default="pending",
        server_default=text("'pending'::character varying"),
        index=True,
    )
    node_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    edge_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    source_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    total_tokens_used: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    estimated_cost_usd: Mapped[float] = mapped_column(
        Float, default=0.0, server_default=text("0.0")
    )
    board_mode: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # onupdate=func.now() is client-side only: a raw-SQL UPDATE from a worker
    # never bumps it. Migration 003 adds a BEFORE UPDATE trigger as well, which
    # is what actually makes updated_at mean "last written" (audit M1).
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index("ix_rabbit_holes_user_created", "user_id", "created_at"),
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed')",
            name="ck_rabbit_holes_status",
        ),
    )

    user: Mapped[User] = relationship(back_populates="rabbit_holes")
    jobs: Mapped[list[Job]] = relationship(
        back_populates="rabbit_hole", cascade="all, delete-orphan"
    )
    sources: Mapped[list[Source]] = relationship(
        back_populates="rabbit_hole", cascade="all, delete-orphan"
    )


class Source(Base):
    __tablename__ = "sources"
    # A page is one source per rabbit hole. Canonical uniqueness is on the
    # *normalised* URL, so "https://x/a", "https://x/a/" and
    # "https://x/a?utm_source=y" are one source rather than three (audit M11).
    #
    # uq_sources_rh_url is kept because workers/utils/db.py upserts with
    # ON CONFLICT (rabbit_hole_id, url); dropping it would break every crawl.
    # It is no longer the dedup key — the length CHECKs below are what keep both
    # indexed columns inside the btree row limit (audit M18).
    __table_args__ = (
        UniqueConstraint("rabbit_hole_id", "url", name="uq_sources_rh_url"),
        UniqueConstraint("rabbit_hole_id", "normalised_url", name="uq_sources_rh_normalised_url"),
        CheckConstraint(
            f"char_length(url) <= {NORMALISED_URL_MAX_LENGTH}", name="ck_sources_url_len"
        ),
        CheckConstraint(
            f"char_length(normalised_url) <= {NORMALISED_URL_MAX_LENGTH}",
            name="ck_sources_normalised_url_len",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    rabbit_hole_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("rabbit_holes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    url: Mapped[str] = mapped_column(Text, nullable=False)
    #: Canonical form of ``url`` — see ``app.services.graph.normalise_url``.
    #: Populated by the ORM default, by the crawler, or by the
    #: ``sources_set_normalised_url`` trigger if neither does.
    normalised_url: Mapped[str] = mapped_column(
        String(NORMALISED_URL_MAX_LENGTH), nullable=False, default=_default_normalised_url
    )
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str | None] = mapped_column(Text)
    author: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    credibility_score: Mapped[float | None] = mapped_column(Float)
    bias_score: Mapped[float | None] = mapped_column(Float)
    s3_blob_key: Mapped[str | None] = mapped_column(Text)
    retrieved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    rabbit_hole: Mapped[RabbitHole] = relationship(back_populates="sources")


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    rabbit_hole_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("rabbit_holes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # UNIQUE is required by `upsert_job_row`'s ON CONFLICT clause (migration 004).
    # Without it every dispatch raised InvalidColumnReference and the orchestrator
    # marked the hole failed.
    celery_task_id: Mapped[str | None] = mapped_column(String(256), index=True, unique=True)
    job_type: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        default="pending",
        server_default=text("'pending'::character varying"),
        index=True,
    )
    source_type: Mapped[str | None] = mapped_column(String(32))
    query: Mapped[str | None] = mapped_column(Text)
    error_message: Mapped[str | None] = mapped_column(Text)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    rabbit_hole: Mapped[RabbitHole] = relationship(back_populates="jobs")


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Named so migration 003 can create exactly these constraints (audit C3):
    # an unnamed FK in the DB would leave autogenerate permanently dirty.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL", name="fk_audit_log_user_id"),
        index=True,
    )
    rabbit_hole_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("rabbit_holes.id", ondelete="SET NULL", name="fk_audit_log_rabbit_hole_id"),
        index=True,
    )
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    details: Mapped[dict] = mapped_column(  # type: ignore[type-arg]
        JSON, default=dict, server_default=text("'{}'::json")
    )
    ip_address: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class BillingUsage(Base):
    __tablename__ = "billing_usage"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE", name="fk_billing_usage_user_id"),
        nullable=False,
        index=True,
    )
    rabbit_hole_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("rabbit_holes.id", ondelete="CASCADE", name="fk_billing_usage_rabbit_hole_id"),
        nullable=False,
        index=True,
    )
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, server_default=text("0.0"))
    operation: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
