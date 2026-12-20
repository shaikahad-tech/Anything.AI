"""
Ingestion orchestrator.

Receives a topic, dispatches query expansion to the workers, and records the job
in PostgreSQL so progress is observable.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.celery_client import EXPAND_ENTITY, EXPAND_TOPIC, send_task
from app.db.models import Job, RabbitHole
from app.pubsub import PubSub
from rhm_shared_types.models import SourceType

log = structlog.get_logger(__name__)


class IngestionService:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._pubsub = PubSub()

    async def start(
        self,
        rabbit_hole_id: uuid.UUID,
        topic: str,
        depth: int,
        source_types: list[SourceType],
    ) -> None:
        task_id = await send_task(
            EXPAND_TOPIC,
            kwargs={
                "rabbit_hole_id": str(rabbit_hole_id),
                "topic": topic,
                "depth": depth,
                "source_types": [st.value for st in source_types],
            },
            queue="crawl",
        )

        self._db.add(
            Job(
                rabbit_hole_id=rabbit_hole_id,
                celery_task_id=task_id,
                job_type="expansion",
                status="running",
                query=topic,
                started_at=datetime.now(UTC),
            )
        )

        await self._pubsub.publish(
            f"rhm:graph:{rabbit_hole_id}",
            _event(
                "job_progress",
                str(rabbit_hole_id),
                {"stage": "expansion", "status": "running"},
            ),
        )

        log.info("ingestion.started", rabbit_hole_id=str(rabbit_hole_id), topic=topic)

    async def expand_node(self, rh: RabbitHole, node_id: str, depth: int) -> None:
        task_id = await send_task(
            EXPAND_ENTITY,
            kwargs={
                "rabbit_hole_id": str(rh.id),
                "node_id": node_id,
                "depth": depth,
            },
            queue="crawl",
        )

        self._db.add(
            Job(
                rabbit_hole_id=rh.id,
                celery_task_id=task_id,
                job_type="entity_expansion",
                status="running",
                query=node_id,
                started_at=datetime.now(UTC),
            )
        )

        log.info("node.expanded", rabbit_hole_id=str(rh.id), node_id=node_id)


def _event(event_type: str, rabbit_hole_id: str, payload: dict) -> str:
    import json

    return json.dumps(
        {
            "type": event_type,
            "rabbit_hole_id": rabbit_hole_id,
            "payload": payload,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    )
