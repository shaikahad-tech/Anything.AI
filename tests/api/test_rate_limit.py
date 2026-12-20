"""
Rate limiter tests — per-request counting and fail-open behaviour.

The limiter is driven through an in-memory fake of the Redis sorted-set API, so
no Redis is needed. Time is frozen so "two requests in the same instant" is a
deterministic, not a lucky, condition.

Each test names the defect it protects against.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.middleware import rate_limit as rate_limit_mod
from app.middleware.rate_limit import RateLimiter

# ---------------------------------------------------------------------------
# Fake Redis: real sorted-set semantics for the four commands the limiter uses
# ---------------------------------------------------------------------------


class FakePipeline:
    def __init__(self, redis: FakeRedis) -> None:
        self._redis = redis
        self._ops: list[tuple] = []

    def zremrangebyscore(self, key, low, high):
        self._ops.append(("zremrangebyscore", key, low, high))
        return self

    def zadd(self, key, mapping):
        self._ops.append(("zadd", key, mapping))
        return self

    def zcard(self, key):
        self._ops.append(("zcard", key))
        return self

    def expire(self, key, ttl):
        self._ops.append(("expire", key, ttl))
        return self

    async def execute(self):
        results: list[object] = []
        for op in self._ops:
            name, key = op[0], op[1]
            if name == "zremrangebyscore":
                low, high = op[2], op[3]
                zset = self._redis.zsets.setdefault(key, {})
                for member, score in list(zset.items()):
                    if low <= score <= high:
                        del zset[member]
                results.append(0)
            elif name == "zadd":
                zset = self._redis.zsets.setdefault(key, {})
                zset.update(op[2])
                results.append(len(op[2]))
            elif name == "zcard":
                results.append(len(self._redis.zsets.get(key, {})))
            else:
                self._redis.ttls[key] = op[2]
                results.append(True)
        return results


class FakeRedis:
    def __init__(self) -> None:
        self.zsets: dict[str, dict[str, float]] = {}
        self.ttls: dict[str, int] = {}

    def pipeline(self) -> FakePipeline:
        return FakePipeline(self)


@pytest.fixture
def frozen_clock(monkeypatch):
    """Freeze time.time() so two calls land on the identical timestamp."""
    now = 1_700_000_000.0
    monkeypatch.setattr(rate_limit_mod.time, "time", lambda: now)
    return now


@pytest.fixture
def fake_redis(monkeypatch):
    redis = FakeRedis()

    def get_redis():
        return redis

    monkeypatch.setattr(rate_limit_mod, "get_redis", get_redis)
    monkeypatch.setattr(rate_limit_mod.settings, "RATE_LIMIT_ENABLED", True)
    return redis


def limiter(max_requests: int = 3, window_seconds: int = 3600) -> RateLimiter:
    return RateLimiter(key_prefix="test", max_requests=max_requests, window_seconds=window_seconds)


# ---------------------------------------------------------------------------
# Counting
# ---------------------------------------------------------------------------


async def test_two_requests_in_the_same_instant_both_count(frozen_clock, fake_redis):
    """
    Guards the original undercount: the sorted-set member was str(time.time()),
    so two requests in one clock tick collided into a single entry and the second
    request was free. With a limit of 2, the third call must be rejected —
    proving the first two were both counted.
    """
    rl = limiter(max_requests=2)

    await rl.check("user-1")
    await rl.check("user-1")

    key = "ratelimit:test:user-1"
    assert len(fake_redis.zsets[key]) == 2, "both same-instant requests must be recorded"

    with pytest.raises(HTTPException) as excinfo:
        await rl.check("user-1")
    assert excinfo.value.status_code == 429


async def test_limit_is_enforced_with_a_retry_after_header(frozen_clock, fake_redis):
    """
    Guards a 429 without guidance: the response must tell the client how long to
    wait, or clients retry immediately and hammer the endpoint.
    """
    rl = limiter(max_requests=1, window_seconds=60)
    await rl.check("user-1")

    with pytest.raises(HTTPException) as excinfo:
        await rl.check("user-1")

    assert excinfo.value.status_code == 429
    assert excinfo.value.headers["Retry-After"] == "60"
    assert "1 requests per 60s" in excinfo.value.detail


async def test_limit_is_per_identity(frozen_clock, fake_redis):
    """
    Guards a shared counter: one noisy user must not consume another user's
    budget.
    """
    rl = limiter(max_requests=1)

    await rl.check("user-1")
    await rl.check("user-2")  # must not raise
    with pytest.raises(HTTPException):
        await rl.check("user-1")


async def test_limit_is_per_key_prefix(frozen_clock, fake_redis):
    """
    Guards cross-endpoint leakage: the create budget and the LLM budget must be
    independent counters even for the same identity.
    """
    create = RateLimiter("rabbit_holes", max_requests=1, window_seconds=3600)
    llm = RateLimiter("llm_calls", max_requests=1, window_seconds=3600)

    await create.check("user-1")
    await llm.check("user-1")  # must not raise
    assert set(fake_redis.zsets) == {
        "ratelimit:rabbit_holes:user-1",
        "ratelimit:llm_calls:user-1",
    }


async def test_old_entries_fall_out_of_the_window(monkeypatch, fake_redis):
    """
    Guards a permanent lockout: once entries age past the window they must be
    evicted, so a user is not banned for the lifetime of the key.
    """
    now = 1_700_000_000.0
    monkeypatch.setattr(rate_limit_mod.time, "time", lambda: now)
    rl = limiter(max_requests=1, window_seconds=60)

    await rl.check("user-1")
    with pytest.raises(HTTPException):
        await rl.check("user-1")

    # Jump past the window: the earlier entry must be evicted.
    monkeypatch.setattr(rate_limit_mod.time, "time", lambda: now + 120)
    await rl.check("user-1")
    assert len(fake_redis.zsets["ratelimit:test:user-1"]) == 1


async def test_key_expires_so_counters_do_not_leak(frozen_clock, fake_redis):
    """
    Guards unbounded Redis growth: every counter key must get a TTL.
    """
    rl = limiter(max_requests=5, window_seconds=3600)
    await rl.check("user-1")
    assert fake_redis.ttls["ratelimit:test:user-1"] == 3600


async def test_limiter_is_a_noop_when_disabled(monkeypatch, frozen_clock, fake_redis):
    """
    Guards an operator's ability to switch limiting off: with the flag disabled
    the limiter must not write to Redis or raise at all.
    """
    monkeypatch.setattr(rate_limit_mod.settings, "RATE_LIMIT_ENABLED", False)
    rl = limiter(max_requests=0)

    await rl.check("user-1")
    await rl.check("user-1")
    assert fake_redis.zsets == {}


# ---------------------------------------------------------------------------
# Fail-open
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [ConnectionError("redis down"), OSError("no route to host"), RuntimeError("boom")],
)
async def test_limiter_fails_open_when_redis_is_unavailable(monkeypatch, frozen_clock, failure):
    """
    Guards the original 500-storm: a Redis outage must not take the API down.
    The limiter logs and lets the request through.
    """

    def get_redis():
        raise failure

    monkeypatch.setattr(rate_limit_mod, "get_redis", get_redis)
    monkeypatch.setattr(rate_limit_mod.settings, "RATE_LIMIT_ENABLED", True)

    # Must return normally, not raise.
    await limiter(max_requests=0).check("user-1")


async def test_limiter_fails_open_when_the_pipeline_raises(monkeypatch, frozen_clock):
    """
    Guards a partially broken connection: the client builds fine but the
    pipeline command fails. Still fail open.
    """

    class BrokenRedis:
        def pipeline(self):
            raise ConnectionError("connection lost")

    monkeypatch.setattr(rate_limit_mod, "get_redis", lambda: BrokenRedis())
    monkeypatch.setattr(rate_limit_mod.settings, "RATE_LIMIT_ENABLED", True)

    await limiter(max_requests=0).check("user-1")


async def test_shared_limiters_are_wired_to_settings():
    """
    Guards against the limiter being defined but never configured: the exported
    limiters must carry the configured per-hour budgets.
    """
    assert (
        rate_limit_mod.create_limiter.max_requests
        == rate_limit_mod.settings.RATE_LIMIT_CREATE_PER_HOUR
    )
    assert (
        rate_limit_mod.llm_limiter.max_requests == rate_limit_mod.settings.RATE_LIMIT_LLM_PER_HOUR
    )
    assert rate_limit_mod.create_limiter.window_seconds == 3600
    assert rate_limit_mod.llm_limiter.key_prefix == "llm_calls"
