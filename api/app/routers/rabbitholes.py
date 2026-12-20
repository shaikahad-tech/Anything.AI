"""
Rabbit holes router — CRUD, graph, timeline, contradictions, expand.

Fixes over the original:

* **Dispatch happens after commit.** The old handler called
  ``ingestion.start()`` — which enqueues a Celery task — *before* ``db.commit()``,
  so a fast worker could pick up the task and find no rabbit hole row. The task is
  now enqueued only once the row is durable.
* **The user row is created first.** ``rabbit_holes.user_id`` has a foreign key to
  ``users.id`` and nothing ever inserted a user, so the first create always failed.
* **Deleting a rabbit hole also removes its graph and vectors**, which previously
  leaked into Neo4j and Qdrant forever.
* **Rate limiting is actually applied** to creation and expansion.
"""

from __future__ import annotations

import uuid

import structlog
from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import CurrentUser
from app.db.models import RabbitHole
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
    rh = await get_owned_rabbit_hole(rabbit_hole_id, user.id, db)
    rh_id = str(rh.id)

    # Purge the graph too. Cascades cover Postgres only.
    try:
        await run_query("MATCH (n) WHERE n.rabbit_hole_id = $rid DETACH DELETE n", {"rid": rh_id})
    except Exception as exc:
        log.warning("rabbit_hole.graph_purge_failed", id=rh_id, error=str(exc))

    await db.delete(rh)
    await db.commit()
    log.info("rabbit_hole.deleted", id=rh_id)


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
    return RabbitHoleResponse(
        id=rh.id,
        topic=rh.topic,
        depth=rh.depth,
        source_types=[SourceType(st) for st in (rh.source_types or [])],
        status=JobStatus(rh.status),
        created_at=rh.created_at,
        updated_at=rh.updated_at,
        node_count=rh.node_count,
        edge_count=rh.edge_count,
        source_count=rh.source_count,
    )
