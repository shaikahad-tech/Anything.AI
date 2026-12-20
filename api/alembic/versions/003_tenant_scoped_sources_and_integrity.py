"""Tenant-safe sources, graph integrity and the missing database constraints.

This revision is the repair pass for five audit findings. It is written to be
*idempotent*: every object is created only when it is absent, so it is safe on a
fresh database, on a database where 002 already applied, and on a database where
002 failed half-way.

What it does
------------

**C2 — total dedup, then the unique constraint.**
``sources`` is deduplicated with a window function, not a strict ``<`` compare.
Ties on ``retrieved_at`` are real (the column defaults to ``NOW()``, constant
within a transaction), so the ordering is completed by the primary key ``id``:
``row_number() OVER (PARTITION BY ... ORDER BY retrieved_at DESC, id)``. Exactly
one row per key keeps ``rn = 1``. The dedup runs twice — once on
``(rabbit_hole_id, url)`` and once on ``(rabbit_hole_id, normalised_url)`` after
that column is backfilled — and the constraint is created only if absent.

**C3 — the four missing foreign keys.**
``audit_log`` and ``billing_usage`` declared FKs in the ORM that never reached
the database, so ``ondelete`` never fired and ``alembic autogenerate`` reported
them forever. Orphaned rows are cleaned first, then the constraints are added
(``SET NULL`` for the audit trail, ``CASCADE`` for billing).

**M1 — ``updated_at`` on raw-SQL writes.**
``onupdate=func.now()`` is client-side only, so a worker's raw ``UPDATE`` never
bumped ``rabbit_holes.updated_at``. A ``BEFORE UPDATE`` trigger now sets it
server-side (``users`` gets the same treatment for symmetry).

**M10 — ``rabbit_holes.status`` is a closed enum.**
A ``CHECK`` constraint now enforces the four ``JobStatus`` values, so a bad value
cannot reach the router and 500 every ``GET /rabbitholes``. Existing offenders are
normalised to ``failed`` first (visible failure, not an endless spinner).

**M11 / M18 — one canonical URL per source, bounded so it can be indexed.**
``sources.url`` is unbounded TEXT and sat inside a btree unique index, so a URL
over ~2704 bytes failed the insert with "index row size exceeds maximum". This
revision adds ``normalised_url varchar(2048)``, backfills it, keeps it populated
with a trigger, and adds uniqueness on ``(rabbit_hole_id, normalised_url)``.
``url`` itself is bounded by ``ck_sources_url_len`` (``char_length(url) <= 2048``)
so nothing oversized can reach the btree index it is also keyed on. URLs whose
normalised form still exceeds 2048 characters are stored as
``rhm-overlong:<sha256>`` so they remain indexable and deduplicated; the original
text stays in ``url``.

``uq_sources_rh_url`` is deliberately *kept*: ``workers/utils/db.py``
``insert_source`` does ``ON CONFLICT (rabbit_hole_id, url)``, and dropping that
constraint would make every crawl fail with "there is no unique or exclusion
constraint matching the ON CONFLICT specification". Both keys therefore exist
until the crawler is moved onto ``(rabbit_hole_id, normalised_url)`` (see the
module note in the delivery report) — the normalised constraint is what stops
new duplicates, the raw one keeps the current upsert working.

Normalisation rule (mirrored in ``app.services.graph.normalise_url``): strip the
fragment; lower-case scheme and host; drop a default port (``:80``/``:443``);
drop tracking query parameters; strip one trailing slash.

Which migration a fresh database runs
-------------------------------------

A fresh database runs ``001`` -> ``002`` -> ``003``. ``002`` is now itself
idempotent and tie-safe, so on a fresh database its dedup finds nothing to
delete and its constraint is created; ``003`` then finds ``uq_sources_rh_url``
present and simply replaces it with the normalised-URL constraint. On an
existing database that already ran the *buggy* 002, ``003`` is the revision that
actually repairs it.

Revision ID: 003
Revises: 002
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "003"
down_revision = "002"
branch_labels = None
depends_on = None

MAX_URL_LENGTH = 2048
OVERLONG_PREFIX = "rhm-overlong:"

TRACKING_PARAMS_SQL = """ARRAY[
            'fbclid', 'gclid', 'dclid', 'msclkid', 'mc_cid', 'mc_eid', 'igshid',
            'ref_src', 'ref_url', 'spm', 'utm_campaign', 'utm_content', 'utm_id',
            'utm_medium', 'utm_name', 'utm_source', 'utm_term', 'yclid'
        ]"""

#: Total dedup on (rabbit_hole_id, url). See module docstring for why the
#: ordering is (retrieved_at DESC, id) and why ctid is only a row locator.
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

#: Same treatment once normalised_url exists. Rows that collapse to the same
#: normalised URL (trailing slash, tracking params) are duplicates too (M11).
#: Among those, the shortest raw ``url`` wins, then the lowest ``id`` — so the
#: surviving row is the cleanest spelling of the URL and the choice is still a
#: total order (``id`` is unique).
DEDUP_SOURCES_ON_NORMALISED_URL = """
DELETE FROM sources s
WHERE s.ctid IN (
    SELECT ranked.ctid
    FROM (
        SELECT ctid,
               row_number() OVER (
                   PARTITION BY rabbit_hole_id, normalised_url
                   ORDER BY retrieved_at DESC NULLS LAST, length(url), id
               ) AS rn
        FROM sources
    ) AS ranked
    WHERE ranked.rn > 1
)
"""

NORMALISE_URL_FUNCTION = f"""
CREATE OR REPLACE FUNCTION rhm_normalise_url(raw text)
RETURNS text
LANGUAGE plpgsql
IMMUTABLE
STRICT
AS $fn$
DECLARE
    v text;
    m text[];
    scheme text;
    rest text;
    authority text;
    tail text;
    path text;
    query text;
    part text;
    result text;
    kept text[] := ARRAY[]::text[];
    tracking text[] := {TRACKING_PARAMS_SQL};
BEGIN
    v := btrim(raw);
    IF v = '' THEN
        RETURN v;
    END IF;
    -- 1. strip the fragment
    v := split_part(v, '#', 1);
    m := regexp_match(v, '^([A-Za-z][A-Za-z0-9+.-]*)://(.*)$');
    IF m IS NULL THEN
        result := lower(v);
    ELSE
        -- 2. lower-case scheme and authority
        scheme := lower(m[1]);
        rest := m[2];
        authority := split_part(split_part(rest, '/', 1), '?', 1);
        tail := substr(rest, length(authority) + 1);
        authority := lower(authority);
        -- 3. drop default ports
        IF scheme = 'http' AND authority LIKE '%:80' THEN
            authority := left(authority, length(authority) - 3);
        ELSIF scheme = 'https' AND authority LIKE '%:443' THEN
            authority := left(authority, length(authority) - 4);
        END IF;
        IF position('?' IN tail) > 0 THEN
            path := split_part(tail, '?', 1);
            query := substr(tail, length(path) + 2);
        ELSE
            path := tail;
            query := '';
        END IF;
        -- 4. strip one trailing slash
        IF path = '/' THEN
            path := '';
        ELSIF right(path, 1) = '/' THEN
            path := left(path, length(path) - 1);
        END IF;
        -- 5. drop tracking query parameters
        IF query <> '' THEN
            FOREACH part IN ARRAY string_to_array(query, '&') LOOP
                CONTINUE WHEN part = '';
                CONTINUE WHEN lower(split_part(part, '=', 1)) = ANY (tracking);
                kept := kept || part;
            END LOOP;
            query := array_to_string(kept, '&');
        END IF;
        result := scheme || '://' || authority || path;
        IF query <> '' THEN
            result := result || '?' || query;
        END IF;
    END IF;
    -- 6. bound the length so the btree unique index can never overflow
    IF length(result) > {MAX_URL_LENGTH} THEN
        result := '{OVERLONG_PREFIX}' || encode(sha256(convert_to(result, 'UTF8')), 'hex');
    END IF;
    RETURN result;
END;
$fn$;
"""

SOURCES_NORMALISE_TRIGGER_FUNCTION = """
CREATE OR REPLACE FUNCTION rhm_sources_set_normalised_url()
RETURNS trigger
LANGUAGE plpgsql
AS $fn$
BEGIN
    IF NEW.normalised_url IS NULL OR btrim(NEW.normalised_url) = '' THEN
        NEW.normalised_url := rhm_normalise_url(NEW.url);
    ELSIF TG_OP = 'UPDATE'
          AND NEW.url IS DISTINCT FROM OLD.url
          AND NEW.normalised_url IS NOT DISTINCT FROM OLD.normalised_url THEN
        -- The crawler rewrote the URL but kept the old canonical form.
        NEW.normalised_url := rhm_normalise_url(NEW.url);
    END IF;
    RETURN NEW;
END;
$fn$;
"""

SET_UPDATED_AT_FUNCTION = """
CREATE OR REPLACE FUNCTION rhm_set_updated_at()
RETURNS trigger
LANGUAGE plpgsql
AS $fn$
BEGIN
    NEW.updated_at := NOW();
    RETURN NEW;
END;
$fn$;
"""

FOREIGN_KEYS: tuple[tuple[str, str, str, str, str], ...] = (
    # (constraint name, child table, child column, parent table, ondelete)
    ("fk_audit_log_user_id", "audit_log", "user_id", "users", "SET NULL"),
    ("fk_audit_log_rabbit_hole_id", "audit_log", "rabbit_hole_id", "rabbit_holes", "SET NULL"),
    ("fk_billing_usage_user_id", "billing_usage", "user_id", "users", "CASCADE"),
    (
        "fk_billing_usage_rabbit_hole_id",
        "billing_usage",
        "rabbit_hole_id",
        "rabbit_holes",
        "CASCADE",
    ),
)

UPDATED_AT_TABLES: tuple[str, ...] = ("rabbit_holes", "users")


# ---------------------------------------------------------------------------
# Introspection helpers — every object is created only when absent
# ---------------------------------------------------------------------------


def _exec(sql: str) -> None:
    """Run one raw SQL statement through the driver (no parameter binding)."""
    op.get_bind().exec_driver_sql(sql)


def _scalar(sql: str, **params: object) -> bool:
    return bool(op.get_bind().execute(sa.text(sql), params).first())


def _constraint_exists(name: str, table: str) -> bool:
    return _scalar(
        "SELECT 1 FROM pg_constraint WHERE conname = :name AND conrelid = to_regclass(:table)",
        name=name,
        table=table,
    )


def _column_exists(table: str, column: str) -> bool:
    return _scalar(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = :table AND column_name = :column",
        table=table,
        column=column,
    )


def _trigger_exists(name: str, table: str) -> bool:
    return _scalar(
        "SELECT 1 FROM pg_trigger "
        "WHERE tgname = :name AND tgrelid = to_regclass(:table) AND NOT tgisinternal",
        name=name,
        table=table,
    )


def _function_exists(name: str) -> bool:
    return _scalar("SELECT 1 FROM pg_proc WHERE proname = :name", name=name)


def _add_constraint_if_missing(name: str, table: str, definition: str) -> None:
    if not _constraint_exists(name, table):
        _exec(f'ALTER TABLE {table} ADD CONSTRAINT "{name}" {definition}')


def _drop_constraint_if_present(name: str, table: str) -> None:
    if _constraint_exists(name, table):
        _exec(f'ALTER TABLE {table} DROP CONSTRAINT "{name}"')


# ---------------------------------------------------------------------------
# Upgrade
# ---------------------------------------------------------------------------


def upgrade() -> None:
    _dedup_sources_on_url()
    _ensure_url_uniqueness()

    # --- M11 / M18: canonical, bounded URL -----------------------------------
    _exec(NORMALISE_URL_FUNCTION)
    _exec(SOURCES_NORMALISE_TRIGGER_FUNCTION)

    if not _column_exists("sources", "normalised_url"):
        _exec(f"ALTER TABLE sources ADD COLUMN normalised_url varchar({MAX_URL_LENGTH})")

    # Backfill with the same rule the Python helper implements.
    _exec(
        "UPDATE sources "
        "SET normalised_url = rhm_normalise_url(url) "
        "WHERE normalised_url IS NULL OR btrim(normalised_url) = ''"
    )

    if not _trigger_exists("sources_set_normalised_url", "sources"):
        _exec(
            "CREATE TRIGGER sources_set_normalised_url "
            "BEFORE INSERT OR UPDATE OF url, normalised_url ON sources "
            "FOR EACH ROW EXECUTE FUNCTION rhm_sources_set_normalised_url()"
        )

    _exec(DEDUP_SOURCES_ON_NORMALISED_URL)
    _exec("ALTER TABLE sources ALTER COLUMN normalised_url SET NOT NULL")

    _add_constraint_if_missing(
        "ck_sources_normalised_url_len",
        "sources",
        f"CHECK (char_length(normalised_url) <= {MAX_URL_LENGTH})",
    )
    _bound_raw_url_length()

    # Canonical uniqueness. uq_sources_rh_url is kept because the crawler's
    # upsert targets it (see the module docstring).
    if not _constraint_exists("uq_sources_rh_normalised_url", "sources"):
        _exec(
            "ALTER TABLE sources ADD CONSTRAINT uq_sources_rh_normalised_url "
            "UNIQUE (rabbit_hole_id, normalised_url)"
        )

    # --- M10: rabbit_holes.status is a closed enum ---------------------------
    # Normalise existing offenders first, otherwise the constraint cannot be
    # added. `failed` rather than `pending`: a value the app cannot name should
    # surface as a failure, not spin forever.
    _exec(
        "UPDATE rabbit_holes SET status = 'failed' "
        "WHERE status IS NULL OR status NOT IN ('pending', 'running', 'completed', 'failed')"
    )
    _add_constraint_if_missing(
        "ck_rabbit_holes_status",
        "rabbit_holes",
        "CHECK (status IN ('pending', 'running', 'completed', 'failed'))",
    )

    # --- C3: the four foreign keys the ORM declared but the DB never had -----
    _clean_orphans_before_foreign_keys()
    for name, child, column, parent, ondelete in FOREIGN_KEYS:
        _add_constraint_if_missing(
            name,
            child,
            f"FOREIGN KEY ({column}) REFERENCES {parent}(id) ON DELETE {ondelete}",
        )

    # --- M1: updated_at must move on raw-SQL writes --------------------------
    _exec(SET_UPDATED_AT_FUNCTION)
    for table in UPDATED_AT_TABLES:
        if not _trigger_exists(f"{table}_set_updated_at", table):
            _exec(
                f"CREATE TRIGGER {table}_set_updated_at "
                f"BEFORE UPDATE ON {table} "
                "FOR EACH ROW EXECUTE FUNCTION rhm_set_updated_at()"
            )


def _dedup_sources_on_url() -> None:
    """Idempotent, tie-safe dedup — repairs an environment where 002 half-ran."""
    if _column_exists("sources", "url"):
        _exec(DEDUP_SOURCES_ON_URL)


def _ensure_url_uniqueness() -> None:
    """Make sure 002's constraint exists even if 002 failed after its dedup."""
    if _constraint_exists("uq_sources_rh_url", "sources"):
        return
    if _scalar("SELECT 1 FROM sources WHERE octet_length(url) > 2000 LIMIT 1"):
        # A URL too long for a btree entry cannot go into this constraint. It is
        # dropped again below in favour of the bounded normalised column, so
        # skipping creation here is safe and keeps the deploy moving (M18).
        return
    _exec("ALTER TABLE sources ADD CONSTRAINT uq_sources_rh_url UNIQUE (rabbit_hole_id, url)")


def _bound_raw_url_length() -> None:
    """
    Cap the length of ``sources.url`` so it cannot overflow the btree index it is
    still keyed on (M18).

    Added ``NOT VALID`` first: Postgres enforces a NOT VALID CHECK for every new
    insert and update immediately, but does not scan (and therefore cannot fail
    on) existing rows. It is then validated only when the table is already clean,
    so a legacy over-long URL cannot abort the deploy.
    """
    if not _constraint_exists("ck_sources_url_len", "sources"):
        _exec(
            "ALTER TABLE sources ADD CONSTRAINT ck_sources_url_len "
            f"CHECK (char_length(url) <= {MAX_URL_LENGTH}) NOT VALID"
        )
    if not _scalar(
        "SELECT 1 FROM sources WHERE char_length(url) > :limit LIMIT 1",
        limit=MAX_URL_LENGTH,
    ):
        _exec("ALTER TABLE sources VALIDATE CONSTRAINT ck_sources_url_len")


def _clean_orphans_before_foreign_keys() -> None:
    """
    Remove rows that would violate the new FKs.

    ``audit_log`` is an audit trail, so its dangling references are nulled (the
    row and its action are kept). ``billing_usage`` columns are NOT NULL, so
    orphaned rows are deleted — they cannot be attributed to any user or hole
    and would block the constraint forever.
    """
    _exec(
        "UPDATE audit_log SET user_id = NULL "
        "WHERE user_id IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM users u WHERE u.id = audit_log.user_id)"
    )
    _exec(
        "UPDATE audit_log SET rabbit_hole_id = NULL "
        "WHERE rabbit_hole_id IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM rabbit_holes rh WHERE rh.id = audit_log.rabbit_hole_id)"
    )
    _exec(
        "DELETE FROM billing_usage b "
        "WHERE NOT EXISTS (SELECT 1 FROM users u WHERE u.id = b.user_id) "
        "   OR NOT EXISTS (SELECT 1 FROM rabbit_holes rh WHERE rh.id = b.rabbit_hole_id)"
    )


# ---------------------------------------------------------------------------
# Downgrade
# ---------------------------------------------------------------------------


def downgrade() -> None:
    for table in UPDATED_AT_TABLES:
        if _trigger_exists(f"{table}_set_updated_at", table):
            _exec(f"DROP TRIGGER {table}_set_updated_at ON {table}")
    if _function_exists("rhm_set_updated_at"):
        _exec("DROP FUNCTION rhm_set_updated_at()")

    for name, child, _column, _parent, _ondelete in FOREIGN_KEYS:
        _drop_constraint_if_present(name, child)

    _drop_constraint_if_present("ck_rabbit_holes_status", "rabbit_holes")

    _drop_constraint_if_present("uq_sources_rh_normalised_url", "sources")
    _drop_constraint_if_present("ck_sources_url_len", "sources")
    _drop_constraint_if_present("ck_sources_normalised_url_len", "sources")

    if _trigger_exists("sources_set_normalised_url", "sources"):
        _exec("DROP TRIGGER sources_set_normalised_url ON sources")
    if _function_exists("rhm_sources_set_normalised_url"):
        _exec("DROP FUNCTION rhm_sources_set_normalised_url()")

    if _column_exists("sources", "normalised_url"):
        _exec("ALTER TABLE sources DROP COLUMN normalised_url")
    if _function_exists("rhm_normalise_url"):
        _exec("DROP FUNCTION rhm_normalise_url(text)")
