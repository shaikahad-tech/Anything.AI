"""Worker-side Redis pub/sub — synchronous (used from Celery tasks).

Fixes over the original:

* **Failures are visible.** The old ``except Exception: pass`` made a dead Redis
  indistinguishable from a quiet pipeline: the API kept serving a WebSocket that
  would never receive another event and nothing in the logs said why. Failures
  are now logged with the channel and the exception class, and counted.
* **There is a metric.** ``publish_stats()`` exposes monotonic ``published`` /
  ``failed`` counters (and the last error) so a worker health endpoint or a
  Celery beat probe can scrape them without a metrics dependency.
* **Non-JSON payloads do not disappear.** ``datetime``/``UUID``/``Decimal`` in a
  message used to raise inside ``json.dumps`` and be swallowed; serialisation
  now falls back to ``str`` and the coercion is logged.
* **The client is configured for a worker, not a script.** Connect/socket
  timeouts are bounded so a hung Redis cannot stall a crawl for minutes, and a
  connection-level error drops the cached client so the next publish reconnects
  instead of reusing a dead pool forever.

Publishing stays best-effort by contract: a WebSocket event must never fail the
pipeline task that produced it. It is no longer *silent*, which was the bug.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final

import redis
import structlog

log = structlog.get_logger(__name__)

REDIS_URL: Final = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
CHANNEL_PREFIX: Final = "rhm:graph:"
SOCKET_TIMEOUT: Final = 2.0
SOCKET_CONNECT_TIMEOUT: Final = 2.0

_redis: redis.Redis | None = None
_client_lock = threading.Lock()

_stats_lock = threading.Lock()
_published = 0
_failed = 0
_last_error: str | None = None


def _get_redis() -> redis.Redis:
    """Return the process-wide Redis client, creating it on first use."""
    global _redis
    if _redis is None:
        with _client_lock:
            if _redis is None:
                _redis = redis.from_url(
                    REDIS_URL,
                    decode_responses=True,
                    socket_timeout=SOCKET_TIMEOUT,
                    socket_connect_timeout=SOCKET_CONNECT_TIMEOUT,
                    health_check_interval=30,
                )
    return _redis


def _reset_redis() -> None:
    """Drop the cached client so the next publish builds a fresh connection."""
    global _redis
    with _client_lock:
        _redis = None


def _record(ok: bool, error: str | None = None) -> None:
    global _published, _failed, _last_error
    with _stats_lock:
        if ok:
            _published += 1
        else:
            _failed += 1
            _last_error = error


def publish_stats() -> dict[str, int | str | None]:
    """Snapshot of the publish counters — cheap, safe to call from any thread."""
    with _stats_lock:
        return {
            "published": _published,
            "failed": _failed,
            "last_error": _last_error,
        }


def _serialise(message: Mapping[str, Any], channel: str) -> str:
    try:
        return json.dumps(message)
    except (TypeError, ValueError) as exc:
        # A datetime or UUID slipped into the payload. Coerce instead of losing
        # the event entirely, but say so — the caller should be passing strings.
        log.warning(
            "pubsub.serialise_coerced",
            channel=channel,
            error=str(exc),
            payload_keys=sorted(str(k) for k in message),
        )
        return json.dumps(message, default=str)


def publish_ws(rabbit_hole_id: str, message: dict[str, Any]) -> None:
    """Publish a graph event to the WebSocket channel for this rabbit hole.

    Never raises: WebSocket delivery is advisory and must not fail a pipeline
    task. Every failure is logged with context and counted in ``publish_stats``.
    """
    if not rabbit_hole_id:
        log.warning("pubsub.publish_missing_rabbit_hole_id", event_type=message.get("type"))
        _record(False, "missing rabbit_hole_id")
        return

    channel = f"{CHANNEL_PREFIX}{rabbit_hole_id}"
    try:
        payload = _serialise(message, channel)
        receivers = _get_redis().publish(channel, payload)
    except (redis.RedisError, OSError) as exc:
        _record(False, f"{type(exc).__name__}: {exc}")
        log.warning(
            "pubsub.publish_failed",
            channel=channel,
            event_type=message.get("type"),
            rabbit_hole_id=rabbit_hole_id,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        # A connection-level failure invalidates the cached client; the next
        # publish should build a new pool rather than reuse a broken one.
        _reset_redis()
        return
    except Exception as exc:
        _record(False, f"{type(exc).__name__}: {exc}")
        log.exception(
            "pubsub.publish_unexpected",
            channel=channel,
            event_type=message.get("type"),
            rabbit_hole_id=rabbit_hole_id,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        return

    _record(True)
    log.debug(
        "pubsub.published",
        channel=channel,
        event_type=message.get("type"),
        receivers=receivers,
    )


def ws_event(event_type: str, rabbit_hole_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Build a WebSocket message with a real UTC timestamp.

    Every worker used to hand-build these and half of them sent ``timestamp: ""``,
    which the client could not order. One constructor, one format.
    """
    return {
        "type": event_type,
        "rabbit_hole_id": rabbit_hole_id,
        "payload": payload,
        "timestamp": datetime.now(UTC).isoformat(),
    }


def publish_ws_batch(
    rabbit_hole_id: str,
    messages: list[dict[str, Any]],
    *,
    batch_size: int = 100,
) -> int:
    """
    Publish many events in as few round trips as possible.

    Extraction used to call ``publish_ws`` once per claim. Each call is a
    blocking PUBLISH with a 2 s socket timeout, so 500 claims during a Redis
    degradation could burn 1,000 s inside a 900 s soft time limit — which then
    timed out, retried, and re-billed the LLM.

    Returns the number of messages successfully published. Never raises, for the
    same reason ``publish_ws`` does not.
    """
    if not rabbit_hole_id or not messages:
        return 0

    channel = f"{CHANNEL_PREFIX}{rabbit_hole_id}"
    published = 0

    for start in range(0, len(messages), max(batch_size, 1)):
        chunk = messages[start : start + batch_size]
        try:
            pipe = _get_redis().pipeline(transaction=False)
            for message in chunk:
                pipe.publish(channel, _serialise(message, channel))
            results = pipe.execute()
        except (redis.RedisError, OSError) as exc:
            _record(False, f"batch {type(exc).__name__}: {exc}")
            log.warning(
                "pubsub.publish_batch_failed",
                channel=channel,
                attempted=len(chunk),
                error=str(exc),
            )
            continue
        # `PUBLISH` returns the number of clients that received the message.
        # Zero means the event went nowhere — that is a delivery failure, not a
        # success, and the old code counted it as one.
        for result in results:
            if result:
                _record(True, None)
                published += 1
            else:
                _record(False, "no subscribers")

    return published
