"""Alembic environment.

Audit M17: the migration and the ORM disagreed about column types and server
defaults, and autogenerate could not see it — the comparison options were never
enabled, so ``alembic revision --autogenerate`` produced an empty diff on a
schema that was already drifting. ``compare_type`` and ``compare_server_default``
are now on, with a default-comparator that ignores the cosmetic differences
Postgres introduces when it renders a default back (casts, quoting, ``'0'`` vs
``0.0`` for a float). Anything that survives that normalisation is real drift and
is reported.
"""

from __future__ import annotations

import asyncio
import re
from logging.config import fileConfig
from typing import Any

from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import settings
from app.db.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

_CAST_RE = re.compile(r"::[a-z_ ]+(\(\d+\))?")
_WS_RE = re.compile(r"\s+")


def _normalise_default(value: Any) -> str | None:
    """
    Canonical string form of a server default, so comparison is about the value
    and not about how Postgres happened to spell it.

    ``'0'::double precision`` and ``0.0`` normalise to the same thing; so do
    ``'pending'::character varying`` and ``'pending'``.
    """
    if value is None:
        return None
    rendered = _CAST_RE.sub("", str(value))
    rendered = rendered.replace("'", "").replace('"', "")
    rendered = _WS_RE.sub("", rendered).lower()
    if rendered in {"true", "t"}:
        return "true"
    if rendered in {"false", "f"}:
        return "false"
    try:
        number = float(rendered)
    except (TypeError, ValueError):
        return rendered
    return f"{number:.12g}"


def _compare_server_default(*args: Any) -> bool | None:
    """
    Return True when the two rendered server defaults differ.

    Alembic has changed this hook's signature between releases, so the two
    rendered strings are read from the tail of the argument list, where they
    sit in every version:

    * alembic 1.14 (pinned in ``api/requirements.txt``):
      ``(context, inspected_column, metadata_column, inspected_default,
      metadata_default, rendered_inspected_default, rendered_metadata_default)``
    * alembic 1.20:
      ``(context, inspected_column, metadata_column, rendered_inspected_default,
      metadata_default, rendered_metadata_default)``
    """
    if len(args) >= 7:  # alembic <= 1.15 (incl. the 1.14.0 pin)
        rendered_inspected, rendered_metadata = args[5], args[6]
    elif len(args) == 6:  # alembic >= 1.16
        rendered_inspected, rendered_metadata = args[3], args[5]
    else:  # pragma: no cover - defensive
        return None
    left = _normalise_default(rendered_inspected)
    right = _normalise_default(rendered_metadata)
    if left is None and right is None:
        return False
    return left != right


COMPARE_OPTIONS: dict[str, Any] = {
    "compare_type": True,
    "compare_server_default": _compare_server_default,
    "include_schemas": False,
}


def run_migrations_offline() -> None:
    url = settings.DATABASE_URL
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        **COMPARE_OPTIONS,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection):  # type: ignore[no-untyped-def]
    context.configure(connection=connection, target_metadata=target_metadata, **COMPARE_OPTIONS)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    engine = create_async_engine(settings.DATABASE_URL)
    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
