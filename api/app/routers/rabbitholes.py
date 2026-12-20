"""
Rabbit holes router — CRUD, graph, timeline, contradictions, expand.

Fixes over the original:

* **Dispatch happens after commit.** The old handler called
  ``ingestion.start()`` — which enqueues a Celery task — *before* ``db.commit()``,
  so a fast worker could pick up the task and find no rabbit hole row. The task is
  now enqueued only once the row is durable.
* **The user row is created first.** ``rabbit_holes.user_id`` has a foreign key to
  ``users.id`` and nothing ever inserted a user, so the first create always failed.
* **Deleting a rabbit hole actually removes its derived state.** Postgres
  cascades cover the rows only. The handler now also purges the Neo4j subgraph,
  the Qdrant vectors (via ``QdrantSyncStore.delete_by_rabbit_hole``, which
  previously had zero callers — audit S4) and the S3 blobs, each off the event
  loop. Failures are logged loudly and recorded in ``audit_log``; they never fail
  the user's delete.
* **Rate limiting is actually applied** to creation and expansion.
"""

from __future__ import annotations

import asyncio
import uuid

import structlog
from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import AuthUser, CurrentUser
from app.config import settings
from app.db.models import AuditLog, RabbitHole, Source
from app.db.neo4j_client import run_query
from app.deps import DBDep, ensure_user
from app.middleware.rate_limit import create_limiter
from app.services.graph import GraphService
from app.services.ingestion import IngestionService
from rhm_shared_types.models import (
    ContradictionsResponse,
    ExpandNodeRequest,
    GraphResponse,
    JobStatus,
    RabbitHoleCreate,
    RabbitHoleResponse,
    SourceType,
    TimelineResponse,
)

log = structlog.get_logger(__name__)
router = APIRouter(tags=["rabbit-holes"])


@router.post(
    "/rabbitholes",
    response_model=RabbitHoleResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_rabbit_hole(
    body: RabbitHoleCreate,
    user: CurrentUser,
    db: DBDep,
) -> RabbitHoleResponse:
    await create_limiter.check(str(user.id))
    user_id = await ensure_user(db, user)

    rh = RabbitHole(
        user_id=user_id,
        topic=body.topic,
        depth=body.depth,
        source_types=[st.value for st in body.source_types],
        status=JobStatus.PENDING.value,
    )
    db.add(rh)
    await db.commit()
    await db.refresh(rh)

    # Row is durable now, so a worker that starts immediately will find it.
    ingestion = IngestionService(db)
    try:
        await ingestion.start(
            rabbit_hole_id=rh.id,
            topic=body.topic,
            depth=body.depth,
            source_types=body.source_types,
        )
        await db.commit()
    except Exception as exc:
        await db.rollback()
        log.error("rabbit_hole.dispatch_failed", id=str(rh.id), error=str(exc))
        rh.status = JobStatus.FAILED.value
        db.add(rh)
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not enqueue the ingestion job. Is the worker broker running?",
        ) from exc

    log.info("rabbit_hole.created", id=str(rh.id), topic=rh.topic)
    return _to_response(rh)


@router.get("/rabbitholes", response_model=list[RabbitHoleResponse])
async def list_rabbit_holes(user: CurrentUser, db: DBDep) -> list[RabbitHoleResponse]:
    result = await db.execute(
        select(RabbitHole)
        .where(RabbitHole.user_id == user.id)
        .order_by(RabbitHole.created_at.desc())
        .limit(200)
    )
    return [_to_response(rh) for rh in result.scalars().all()]


@router.get("/rabbitholes/{rabbit_hole_id}", response_model=RabbitHoleResponse)
async def get_rabbit_hole(
    rabbit_hole_id: uuid.UUID, user: CurrentUser, db: DBDep
) -> RabbitHoleResponse:
    rh = await get_owned_rabbit_hole(rabbit_hole_id, user.id, db)
    return _to_response(rh)


@router.get("/rabbitholes/{rabbit_hole_id}/graph", response_model=GraphResponse)
async def get_graph(rabbit_hole_id: uuid.UUID, user: CurrentUser, db: DBDep) -> GraphResponse:
    rh = await get_owned_rabbit_hole(rabbit_hole_id, user.id, db)
    return await GraphService().get_react_flow_graph(str(rh.id))


@router.get("/rabbitholes/{rabbit_hole_id}/timeline", response_model=TimelineResponse)
async def get_timeline(rabbit_hole_id: uuid.UUID, user: CurrentUser, db: DBDep) -> TimelineResponse:
    rh = await get_owned_rabbit_hole(rabbit_hole_id, user.id, db)
    return await GraphService().get_timeline(str(rh.id))


@router.get(
    "/rabbitholes/{rabbit_hole_id}/contradictions",
    response_model=ContradictionsResponse,
)
async def get_contradictions(
    rabbit_hole_id: uuid.UUID, user: CurrentUser, db: DBDep
) -> ContradictionsResponse:
    rh = await get_owned_rabbit_hole(rabbit_hole_id, user.id, db)
    return await GraphService().get_contradictions(str(rh.id))


@router.post(
    "/rabbitholes/{rabbit_hole_id}/expand",
    status_code=status.HTTP_202_ACCEPTED,
)
async def expand_node(
    rabbit_hole_id: uuid.UUID,
    body: ExpandNodeRequest,
    user: CurrentUser,
    db: DBDep,
) -> dict[str, str]:
    rh = await get_owned_rabbit_hole(rabbit_hole_id, user.id, db)
    await create_limiter.check(f"expand:{user.id}")

    ingestion = IngestionService(db)
    try:
        await ingestion.expand_node(rh, body.node_id, body.depth)
        # The original only flushed, so the Job row was rolled back and lost.
        await db.commit()
    except Exception as exc:
        await db.rollback()
        log.error("rabbit_hole.expand_failed", id=str(rh.id), error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not enqueue the expansion job.",
        ) from exc

    return {"status": "accepted"}


@router.delete(
    "/rabbitholes/{rabbit_hole_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    # Explicit: under `from __future__ import annotations` the `-> None` return
    # annotation resolves to NoneType, which FastAPI treats as a response model
    # and then rejects for a 204.
    response_model=None,
)
async def delete_rabbit_hole(rabbit_hole_id: uuid.UUID, user: CurrentUser, db: DBDep) -> None:
    """
    Delete a rabbit hole and every piece of state derived from it.

    What is removed, and by what:

    * Postgres rows — users/rabbit_holes/sources/jobs/audit_log/billing_usage are
      covered by ``ON DELETE CASCADE``, so ``db.delete`` is enough.
    * The Neo4j subgraph — ``DETACH DELETE`` of every node carrying this
      ``rabbit_hole_id``.
    * Qdrant vectors — ``QdrantSyncStore.delete_by_rabbit_hole``, run in a worker
      thread so the blocking httpx client cannot stall the event loop.
    * S3 blobs — every ``sources.s3_blob_key`` for this rabbit hole, deleted with
      boto3 in a worker thread.

    Failure mode is explicit: a purge failure never fails the request. The rows
    go away regardless (that is what the user asked for), and the failure is
    logged at ERROR and recorded in ``audit_log`` as
    ``rabbit_hole.purge_incomplete`` so it is visible and re-drivable rather than
    silently leaking vectors and blobs forever.
    """
    rh = await get_owned_rabbit_hole(rabbit_hole_id, user.id, db)
    rh_id = str(rh.id)

    # Read the blob keys before the rows disappear. Cascades do not touch S3.
    blob_keys = [
        key
        for key in (
            await db.execute(
                select(Source.s3_blob_key).where(
                    Source.rabbit_hole_id == rh.id, Source.s3_blob_key.is_not(None)
                )
            )
        )
        .scalars()
        .all()
        if key
    ]

    failures = await _purge_derived_state(rh_id, blob_keys)

    await db.delete(rh)
    await db.commit()
    log.info("rabbit_hole.deleted", id=rh_id, purged=not failures)

    if failures:
        await _record_purge_failure(db, user, rh_id, failures)


# ---------------------------------------------------------------------------
# Derived-state purge (audit S4)
# ---------------------------------------------------------------------------


def _delete_vectors_blocking(rabbit_hole_id: str) -> None:
    """Qdrant point deletion. Blocking, so it runs in a thread."""
    # Imported lazily: the workers package pulls in boto3/celery, which the API
    # only needs on this path. Credentials come from Settings, not the worker
    # module's import-time environment snapshot.
    from workers.utils.vector import QdrantSyncStore

    store = QdrantSyncStore(settings.QDRANT_URL, settings.QDRANT_API_KEY)
    store.delete_by_rabbit_hole(rabbit_hole_id)


def _delete_blobs_blocking(keys: list[str]) -> list[str]:
    """S3 blob deletion. Blocking, so it runs in a thread. Returns failed keys."""
    if not keys:
        return []

    import boto3
    from botocore.client import Config

    client = boto3.client(
        "s3",
        endpoint_url=settings.S3_ENDPOINT,
        aws_access_key_id=settings.S3_ACCESS_KEY,
        aws_secret_access_key=settings.S3_SECRET_KEY,
        region_name=settings.S3_REGION,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=5,
            read_timeout=15,
            retries={"max_attempts": 2, "mode": "standard"},
        ),
    )

    failed: list[str] = []
    for key in keys:
        try:
            client.delete_object(Bucket=settings.S3_BUCKET, Key=key)
        except Exception as exc:
            log.error("rabbit_hole.blob_purge_failed", key=key, error=str(exc))
            failed.append(f"s3:{key}")
    return failed


async def _purge_derived_state(rabbit_hole_id: str, blob_keys: list[str]) -> list[str]:
    """
    Best-effort purge of Neo4j, Qdrant and S3 state. Returns a list of failures.

    Never raises: a datastore outage must not turn a user's delete into a 5xx.
    """
    failures: list[str] = []

    try:
        await run_query(
            "MATCH (n) WHERE n.rabbit_hole_id = $rid DETACH DELETE n", {"rid": rabbit_hole_id}
        )
    except Exception as exc:
        log.error("rabbit_hole.graph_purge_failed", id=rabbit_hole_id, error=str(exc))
        failures.append(f"neo4j:{exc.__class__.__name__}")

    try:
        await asyncio.to_thread(_delete_vectors_blocking, rabbit_hole_id)
    except Exception as exc:
        log.error("rabbit_hole.vector_purge_failed", id=rabbit_hole_id, error=str(exc))
        failures.append(f"qdrant:{exc.__class__.__name__}")

    if blob_keys:
        try:
            failed_keys = await asyncio.to_thread(_delete_blobs_blocking, blob_keys)
            failures.extend(failed_keys)
        except Exception as exc:
            log.error("rabbit_hole.blob_purge_failed", id=rabbit_hole_id, error=str(exc))
            failures.append(f"s3:{exc.__class__.__name__}")

    if failures:
        log.error(
            "rabbit_hole.purge_incomplete",
            id=rabbit_hole_id,
            failures=failures,
            blobs=len(blob_keys),
        )
    return failures


async def _record_purge_failure(
    db: AsyncSession, user: AuthUser, rabbit_hole_id: str, failures: list[str]
) -> None:
    """
    Persist an incomplete purge so it is visible after the request is gone.

    The row is deliberately not linked to the rabbit hole that was just deleted
    (its FK would be dangling); the id lives in ``details`` instead.
    """
    try:
        db.add(
            AuditLog(
                user_id=user.id,
                rabbit_hole_id=None,
                action="rabbit_hole.purge_incomplete",
                details={"rabbit_hole_id": rabbit_hole_id, "failures": failures},
            )
        )
        await db.commit()
    except Exception as exc:
        await db.rollback()
        log.error("rabbit_hole.purge_record_failed", id=rabbit_hole_id, error=str(exc))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def get_owned_rabbit_hole(
    rabbit_hole_id: uuid.UUID, user_id: uuid.UUID, db: AsyncSession
) -> RabbitHole:
    """
    Fetch a rabbit hole, but only if this user owns it.

    404 rather than 403 on purpose: revealing that an ID exists but belongs to
    someone else is itself a leak.
    """
    result = await db.execute(
        select(RabbitHole).where(RabbitHole.id == rabbit_hole_id, RabbitHole.user_id == user_id)
    )
    rh = result.scalar_one_or_none()
    if rh is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rabbit hole not found")
    return rh


# Backwards-compatible alias for the original private name.
_get_owned_rh = get_owned_rabbit_hole


def _to_response(rh: RabbitHole) -> RabbitHoleResponse:
    """
    Serialise a row defensively.

    A single unrecognised status or source_type — written by an older worker, or
    by a run that predates the DB check constraint — must not turn every
    GET /rabbitholes into a 500. Unknown values degrade and are logged.
    """
    try:
        status = JobStatus(rh.status)
    except ValueError:
        log.warning("rabbit_hole.unknown_status", id=str(rh.id), status=rh.status)
        status = JobStatus.FAILED

    source_types: list[SourceType] = []
    for raw in rh.source_types or []:
        try:
            source_types.append(SourceType(raw))
        except ValueError:
            log.warning("rabbit_hole.unknown_source_type", id=str(rh.id), value=raw)

    return RabbitHoleResponse(
        id=rh.id,
        topic=rh.topic,
        depth=rh.depth,
        source_types=source_types,
        status=status,
        created_at=rh.created_at,
        updated_at=rh.updated_at,
        node_count=rh.node_count,
        edge_count=rh.edge_count,
        source_count=rh.source_count,
    )
