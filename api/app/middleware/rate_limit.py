"""
Per-identity rate limiting over a Redis sorted set.

Fixed from the original:

* The member was ``str(time.time())``, so two requests in the same clock tick
  collided into one sorted-set entry and were undercounted. Members are now
  unique per request.
* The limiter existed but was never invoked — nothing imported it. It is now a
  FastAPI dependency applied to the expensive endpoints.
* Redis being down no longer turns into a 500 on every request; the limiter fails
  open and logs, because a cache outage should not take the API with it.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass

import structlog
from fastapi import HTTPException, status

from app.config import settings
from app.pubsub import get_redis

log = structlog.get_logger(__name__)


@dataclass(slots=True)
class RateLimiter:
    key_prefix: str
    max_requests: int
    window_seconds: int

    async def check(self, identifier: str) -> None:
        if not settings.RATE_LIMIT_ENABLED:
            return

        key = f"ratelimit:{self.key_prefix}:{identifier}"
        now = time.time()
        window_start = now - self.window_seconds
        # Unique member: two requests in the same millisecond must both count.
        member = f"{now:.6f}:{uuid.uuid4().hex}"

        try:
            redis = get_redis()
            pipe = redis.pipeline()
            pipe.zremrangebyscore(key, 0, window_start)
            pipe.zadd(key, {member: now})
            pipe.zcard(key)
            pipe.expire(key, self.window_seconds)
            results = await pipe.execute()
            count = int(results[2])
        except Exception as exc:
            log.warning("ratelimit.backend_unavailable", error=str(exc), key=key)
            return

        if count > self.max_requests:
            retry_after = self.window_seconds
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"Rate limit exceeded: {self.max_requests} requests per "
                    f"{self.window_seconds}s."
                ),
                headers={"Retry-After": str(retry_after)},
            )


create_limiter = RateLimiter(
    "rabbit_holes", max_requests=settings.RATE_LIMIT_CREATE_PER_HOUR, window_seconds=3600
)
llm_limiter = RateLimiter(
    "llm_calls", max_requests=settings.RATE_LIMIT_LLM_PER_HOUR, window_seconds=3600
)
