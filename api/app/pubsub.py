"""
Redis pub/sub abstraction for WebSocket fanout.

The API subscribes with ``decode_responses=False`` so the binary CRDT channel
works; text channels decode explicitly at the point of use. The original mixed
the two modes across services and then tried ``send_text`` on bytes.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import redis.asyncio as redis
import structlog

from app.config import settings

log = structlog.get_logger(__name__)

_redis_client: redis.Redis | None = None

QUEUE_MAXSIZE = 512


def get_redis() -> redis.Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = redis.from_url(
            settings.REDIS_URL,
            decode_responses=False,
            health_check_interval=30,
            socket_keepalive=True,
        )
    return _redis_client


async def close_redis() -> None:
    global _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None


class PubSub:
    def __init__(self) -> None:
        self._redis = get_redis()

    async def publish(self, channel: str, message: str | bytes) -> None:
        await self._redis.publish(channel, message)

    @asynccontextmanager
    async def subscribe(self, channel: str) -> AsyncGenerator[asyncio.Queue, None]:
        queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAXSIZE)
        ps = self._redis.pubsub()
        await ps.subscribe(channel)

        async def _reader() -> None:
            try:
                async for message in ps.listen():
                    if message.get("type") != "message":
                        continue
                    data = message.get("data")
                    try:
                        queue.put_nowait(data)
                    except asyncio.QueueFull:
                        # Drop the oldest rather than the newest: a reconnecting
                        # client refetches state over REST anyway, and a stuck
                        # consumer must not stall the reader.
                        try:
                            queue.get_nowait()
                            queue.put_nowait(data)
                        except (asyncio.QueueEmpty, asyncio.QueueFull):
                            pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("pubsub.reader_error", channel=channel, error=str(exc))

        task = asyncio.create_task(_reader())
        try:
            yield queue
        finally:
            task.cancel()
            try:
                await ps.unsubscribe(channel)
            finally:
                await ps.aclose()
