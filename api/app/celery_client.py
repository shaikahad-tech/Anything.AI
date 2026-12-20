"""
Celery producer used by the API.

The original API imported ``workers.tasks.expansion`` directly and called
``apply_async`` inline, which had two problems:

1. It made the API package depend on the worker package at import time — the API
   container could not start unless the workers code was installed alongside it.
2. ``apply_async`` is a blocking kombu call, so it stalled the event loop inside
   an ``async def`` endpoint.

Tasks are now dispatched by name over the broker, and every blocking call is
pushed to a thread.
"""

from __future__ import annotations

import asyncio
from typing import Any

import structlog
from celery import Celery

from app.config import settings

log = structlog.get_logger(__name__)

_producer: Celery | None = None


def get_producer() -> Celery:
    global _producer
    if _producer is None:
        _producer = Celery(
            "rhm-api",
            broker=settings.CELERY_BROKER_URL,
            backend=settings.CELERY_RESULT_BACKEND,
        )
        _producer.conf.update(
            task_serializer="json",
            result_serializer="json",
            accept_content=["json"],
            timezone="UTC",
            enable_utc=True,
        )
    return _producer


async def send_task(
    name: str,
    *,
    kwargs: dict[str, Any],
    queue: str,
    countdown: int | None = None,
) -> str:
    """Dispatch a task by name without blocking the event loop. Returns task id."""
    producer = get_producer()

    def _send() -> str:
        result = producer.send_task(
            name,
            kwargs=kwargs,
            queue=queue,
            countdown=countdown,
        )
        return str(result.id)

    task_id = await asyncio.to_thread(_send)
    log.info("celery.dispatched", task=name, queue=queue, task_id=task_id)
    return task_id


# The chord-based orchestrator. The legacy `expand_topic_task` fans out with a
# bare group and has no join point, so nothing could ever signal "all crawls are
# done" — which is why a rabbit hole never reached a terminal status.
RUN_PIPELINE = "workers.pipeline.run_pipeline_task"

# Kept for reference and for the entity-expansion path, which the orchestrator
# does not cover.
EXPAND_TOPIC = "workers.tasks.expansion.expand_topic_task"
EXPAND_ENTITY = "workers.tasks.expansion.expand_entity_task"
