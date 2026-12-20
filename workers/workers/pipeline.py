"""
Pipeline orchestration - the single place the ingestion DAG's control flow lives.

The DAG
-------

    topic ──► expand ──► chord(crawl_article, crawl_reddit, crawl_youtube, crawl_papers)
                                   │
                                   ▼   (chord callback: every crawl returned)
                         chord(extraction x N sources)
                                   │
                                   ▼   (chord callback: every extraction returned)
                         contradiction ──► timeline ──► mark_hole_complete
                                   │
                                   └──► mark_hole_failed   (any stage fails)

Why a chord and not a group
---------------------------
``workers/tasks/expansion.py`` fans crawls out with a bare ``group``, each crawl
fired ``extraction_task`` fire-and-forget, and each extraction fired
``contradiction_task`` on a 30 second countdown. Consequences: contradiction ran
once *per source* (re-adjudicating the same pairs), nothing ever ran "after the
last stage", and a rabbit hole never reached a terminal state.

This module replaces that with a two-level chord. A chord's callback only runs
once every header task has *succeeded*, so exactly one contradiction pass - and
exactly one completion mark - happen per run, after every crawl and every
extraction.

Two entry points, deliberately
------------------------------
* :func:`run_pipeline` (task ``workers.pipeline.run_pipeline_task``) is the
  correct orchestrator: it expands the topic, fans crawls out as a chord and
  owns the whole run. Prefer this.
* Crawl tasks dispatched by the *legacy* path (``expansion.expand_topic_task``,
  which is owned by another engineer and still uses a plain ``group``) cannot be
  wrapped in a chord from here. Those runs are still closed - by a quiet-period
  finaliser: every crawl/extraction completion refreshes a Redis activity key and
  arms one deferred ``finalize_when_quiet_task``; when the hole has been silent
  for ``PIPELINE_QUIET_PERIOD_SECONDS`` the same contradiction → timeline →
  complete tail runs once. So no path leaves a hole "running" forever.

Idempotency
-----------
Every stage is safe to run twice, which is what makes the chord callbacks,
``autoretry`` and the quiet finaliser safe:

* source ids are ``uuid5("rhm:source:{hole}:{url}")`` and ``insert_source``
  upserts on ``(rabbit_hole_id, url)`` - a re-crawl updates, never duplicates;
* claim ids are ``uuid5`` over ``(source_id, span_start, span_end, text)`` and the
  graph step uses ``MERGE`` - a retried extraction rewrites the same nodes;
* contradiction leaves a ``CHECKED`` edge per adjudicated pair and skips pairs it
  has already judged;
* timeline ``MERGE``s events by their deterministic id;
* ``mark_hole_complete`` / ``mark_hole_failed`` are plain status writes;
* the crawl-budget counter is a Redis ``INCR`` and the quiet finaliser holds a
  ``SET NX`` lock, so neither double-fires under concurrent workers.

Nothing here touches the network at import time: the Redis client is created
lazily and the Celery app is the only import-time side effect.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, TypedDict

import redis
import structlog
from celery import chain, chord, group
from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import worker_process_shutdown

from rhm_llm_client import LLMError, SyncChatClient, fast_model
from rhm_llm_prompts import QUERY_EXPANSION_V1
from workers.celery_app import app
from workers.utils.db import set_rabbit_hole_status, update_job_status
from workers.utils.pubsub import publish_ws

log = structlog.get_logger(__name__)

# --- task names ------------------------------------------------------------
# Referenced by name, never by import: ``crawl_*`` and ``extraction`` import
# this module, so importing them back would be a cycle.
CRAWL_TASK_BY_SOURCE_TYPE: Final[dict[str, str]] = {
    "article": "workers.tasks.crawl_article.crawl_article_task",
    "reddit": "workers.tasks.crawl_reddit.crawl_reddit_task",
    "youtube": "workers.tasks.crawl_youtube.crawl_youtube_task",
    "paper": "workers.tasks.crawl_papers.crawl_papers_task",
}
EXTRACTION_TASK_NAME: Final[str] = "workers.tasks.extraction.extraction_task"
CONTRADICTION_TASK_NAME: Final[str] = "workers.tasks.contradiction.contradiction_task"
TIMELINE_TASK_NAME: Final[str] = "workers.tasks.timeline.timeline_task"

RUN_PIPELINE_TASK_NAME: Final[str] = "workers.pipeline.run_pipeline_task"
EXTRACTION_FANOUT_TASK_NAME: Final[str] = "workers.pipeline.extraction_fanout_task"
FINALIZE_HOLE_TASK_NAME: Final[str] = "workers.pipeline.finalize_hole_task"
FINALIZE_WHEN_QUIET_TASK_NAME: Final[str] = "workers.pipeline.finalize_when_quiet_task"
MARK_COMPLETE_TASK_NAME: Final[str] = "workers.pipeline.mark_hole_complete_task"
MARK_FAILED_TASK_NAME: Final[str] = "workers.pipeline.mark_hole_failed_task"

# --- guards ----------------------------------------------------------------
# MAX_COST_PER_RABBIT_HOLE is the spend ceiling for one rabbit hole, in USD.
MAX_COST_PER_RABBIT_HOLE: Final[float] = float(os.environ.get("MAX_COST_PER_RABBIT_HOLE", "2.0"))
# A crawl is one (search angle, source type) pair, so the number of crawls a
# hole may dispatch is bounded by depth: depth 1 → 6, depth 2 (default) → 8,
# depth 3 → 10, hard-capped. Anything beyond that is a runaway expansion.
CRAWL_BUDGET_BASE: Final[int] = int(os.environ.get("CRAWL_BUDGET_BASE", "4"))
CRAWL_BUDGET_PER_DEPTH: Final[int] = int(os.environ.get("CRAWL_BUDGET_PER_DEPTH", "2"))
CRAWL_BUDGET_HARD_CAP: Final[int] = int(os.environ.get("CRAWL_BUDGET_HARD_CAP", "32"))

# --- quiet-period finaliser (legacy, non-chord runs) -----------------------
QUIET_PERIOD_SECONDS: Final[int] = int(os.environ.get("PIPELINE_QUIET_PERIOD_SECONDS", "120"))
MAX_QUIET_DEFERRALS: Final[int] = int(os.environ.get("PIPELINE_MAX_QUIET_DEFERRALS", "20"))

REDIS_URL: Final[str] = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
RUN_STATE_TTL_SECONDS: Final[int] = 6 * 3600
MAX_HANDOFF_TEXT_CHARS: Final[int] = 40000

_redis: redis.Redis | None = None


class PipelineError(RuntimeError):
    """Raised when a pipeline stage cannot produce its output."""


class ExtractionPayload(TypedDict):
    """Everything ``extraction_task`` needs to turn one source into claims."""

    rabbit_hole_id: str
    source_id: str
    url: str
    text: str
    source_type: str
    published_at: str | None
    source_title: str | None
    credibility_score: float | None


@dataclass(frozen=True, slots=True)
class SearchAngle:
    """One (query, source type) pair from query expansion."""

    query: str
    source_type: str
    rationale: str = ""


@dataclass(frozen=True, slots=True)
class ExpansionResult:
    angles: tuple[SearchAngle, ...]
    cost_usd: float


def _get_redis() -> redis.Redis:
    """Lazy client - constructing it must never happen at import time."""
    global _redis
    if _redis is None:
        _redis = redis.from_url(REDIS_URL, decode_responses=True)
    return _redis


def _key(kind: str, rabbit_hole_id: str) -> str:
    return f"rhm:pipeline:{kind}:{rabbit_hole_id}"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _progress(rabbit_hole_id: str, stage: str, status: str, **extra: Any) -> None:
    """Publish one ``job_progress`` event. Never raises."""
    publish_ws(
        rabbit_hole_id,
        {
            "type": "job_progress",
            "rabbit_hole_id": rabbit_hole_id,
            "payload": {"stage": stage, "status": status, **extra},
            "timestamp": _now_iso(),
        },
    )


# ---------------------------------------------------------------------------
# Cost / scale guard
# ---------------------------------------------------------------------------


def crawl_budget(depth: int) -> int:
    """Maximum number of crawl tasks one rabbit hole may dispatch."""
    bounded = max(1, min(int(depth), 5))
    return min(CRAWL_BUDGET_HARD_CAP, CRAWL_BUDGET_BASE + CRAWL_BUDGET_PER_DEPTH * bounded)


def record_cost(rabbit_hole_id: str, usd: float) -> float:
    """Add ``usd`` to the hole's running spend and return the new total."""
    if usd <= 0:
        return spent_cost(rabbit_hole_id)
    try:
        client = _get_redis()
        key = _key("cost_usd", rabbit_hole_id)
        total = float(client.incrbyfloat(key, round(float(usd), 6)))
        client.expire(key, RUN_STATE_TTL_SECONDS)
        return total
    except redis.RedisError as exc:
        log.error(
            "pipeline.cost_guard_unavailable",
            rabbit_hole_id=rabbit_hole_id,
            error=str(exc),
            hint="spend accounting degraded; the guard cannot trip until Redis is back",
        )
        return 0.0


def spent_cost(rabbit_hole_id: str) -> float:
    """Spend recorded for this hole so far (0.0 when unknown)."""
    try:
        raw = _get_redis().get(_key("cost_usd", rabbit_hole_id))
    except redis.RedisError as exc:
        log.error("pipeline.cost_read_failed", rabbit_hole_id=rabbit_hole_id, error=str(exc))
        return 0.0
    try:
        return float(raw) if raw is not None else 0.0
    except (TypeError, ValueError):
        log.error("pipeline.cost_corrupt", rabbit_hole_id=rabbit_hole_id, value=str(raw))
        return 0.0


def cost_exhausted(rabbit_hole_id: str) -> bool:
    return spent_cost(rabbit_hole_id) >= MAX_COST_PER_RABBIT_HOLE


def reserve_crawl_slot(rabbit_hole_id: str, depth: int) -> bool:
    """
    Take one crawl slot for this hole, or refuse.

    Two independent ceilings: the per-depth crawl count (a runaway expansion
    never gets to enqueue 50 crawls) and ``MAX_COST_PER_RABBIT_HOLE``. Redis
    ``INCR`` makes the reservation atomic, so parallel workers cannot race past
    the budget. If Redis is down the guard fails *open* - refusing to crawl
    because a cache is unavailable would break ingestion entirely - but it says
    so loudly, every time.
    """
    budget = crawl_budget(depth)
    if cost_exhausted(rabbit_hole_id):
        log.error(
            "pipeline.cost_budget_exhausted",
            rabbit_hole_id=rabbit_hole_id,
            spent_usd=round(spent_cost(rabbit_hole_id), 4),
            max_cost_usd=MAX_COST_PER_RABBIT_HOLE,
            action="refusing to enqueue further crawls",
        )
        _progress(
            rabbit_hole_id,
            "crawl",
            "budget_exhausted",
            reason="cost",
            spent_usd=round(spent_cost(rabbit_hole_id), 4),
            max_cost_usd=MAX_COST_PER_RABBIT_HOLE,
        )
        return False

    try:
        client = _get_redis()
        key = _key("crawl_dispatched", rabbit_hole_id)
        dispatched = int(client.incr(key))
        client.expire(key, RUN_STATE_TTL_SECONDS)
    except (redis.RedisError, ValueError) as exc:
        log.error(
            "pipeline.crawl_guard_unavailable",
            rabbit_hole_id=rabbit_hole_id,
            error=str(exc),
            hint="crawl budget not enforced for this dispatch",
        )
        return True

    if dispatched > budget:
        log.error(
            "pipeline.crawl_budget_exhausted",
            rabbit_hole_id=rabbit_hole_id,
            dispatched=dispatched,
            budget=budget,
            depth=depth,
            action="refusing to enqueue further crawls",
            hint="raise CRAWL_BUDGET_BASE / CRAWL_BUDGET_PER_DEPTH if this is legitimate",
        )
        _progress(
            rabbit_hole_id,
            "crawl",
            "budget_exhausted",
            reason="crawl_count",
            dispatched=dispatched,
            budget=budget,
            depth=depth,
        )
        return False
    return True


# ---------------------------------------------------------------------------
# Query expansion
# ---------------------------------------------------------------------------


def expand_topic(topic: str, source_types: list[str]) -> ExpansionResult:
    """
    Turn a topic into (query, source type) pairs.

    Uses the same ``QUERY_EXPANSION_V1`` prompt as
    ``workers.tasks.expansion``, through the shared LLM client rather than a
    vendor SDK, so there is one prompt and one provider path.
    """
    chat = SyncChatClient()
    try:
        completion = chat.complete(
            system="You are a research strategist. Return only valid JSON.",
            messages=[{"role": "user", "content": QUERY_EXPANSION_V1.format(topic=topic)}],
            model=fast_model(),
            max_tokens=2048,
            temperature=0.2,
        )
    except LLMError as exc:
        raise PipelineError(f"query expansion failed: {exc}") from exc

    content = completion.text.strip()
    if "```json" in content:
        content = content.split("```json", 1)[1].split("```", 1)[0].strip()
    elif "```" in content:
        content = content.split("```", 1)[1].split("```", 1)[0].strip()

    try:
        plan = json.loads(content)
    except json.JSONDecodeError as exc:
        raise PipelineError(f"query expansion returned invalid JSON: {exc}") from exc
    if not isinstance(plan, dict):
        raise PipelineError("query expansion returned a non-object payload")

    allowed = set(source_types) if source_types else set(CRAWL_TASK_BY_SOURCE_TYPE)
    angles: list[SearchAngle] = []
    for raw in plan.get("search_angles") or []:
        if not isinstance(raw, dict):
            continue
        query = str(raw.get("query") or "").strip()
        source_type = str(raw.get("source_type") or "").strip().lower()
        if not query or source_type not in CRAWL_TASK_BY_SOURCE_TYPE:
            continue
        if source_type not in allowed:
            continue
        angles.append(
            SearchAngle(
                query=query,
                source_type=source_type,
                rationale=str(raw.get("rationale") or ""),
            )
        )

    log.info(
        "pipeline.expanded",
        topic=topic,
        angles=len(angles),
        source_types=sorted(allowed),
        cost_usd=round(float(completion.cost_usd), 4),
    )
    return ExpansionResult(angles=tuple(angles), cost_usd=float(completion.cost_usd))


# ---------------------------------------------------------------------------
# Crawl → extraction hand-off
# ---------------------------------------------------------------------------


def score_source(source_id: str, url: str, source_type: str) -> float | None:
    """
    Credibility for a freshly crawled source, or ``None``.

    Delegates to ``workers.tasks.credibility.score_source_task`` so the scoring
    rules and the ``sources.credibility_score`` / ``Source`` node writes stay in
    one place. It runs inline (``apply``) because extraction needs the number in
    its kwargs, and the computation is arithmetic plus one Neo4j ``SET``.

    A scoring failure must not lose the source: the crawl still hands extraction
    the text, only without a score, and the failure is logged.
    """
    from workers.tasks.credibility import score_source_task

    try:
        result = score_source_task.apply(
            kwargs={"source_id": source_id, "url": url, "source_type": source_type}
        )
        value: Any = result.get(propagate=False)
    except Exception as exc:
        log.error(
            "pipeline.credibility_failed",
            source_id=source_id,
            url=url,
            error=str(exc),
            action="extraction continues without a credibility score",
        )
        return None

    if isinstance(value, BaseException):
        log.error(
            "pipeline.credibility_failed",
            source_id=source_id,
            url=url,
            error=str(value),
            action="extraction continues without a credibility score",
        )
        return None
    if not isinstance(value, dict):
        log.error("pipeline.credibility_bad_result", source_id=source_id, result=repr(value)[:200])
        return None
    score = value.get("credibility_score")
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        log.error("pipeline.credibility_bad_score", source_id=source_id, score=repr(score))
        return None
    return float(score)


def build_payload(
    *,
    rabbit_hole_id: str,
    source_id: str,
    url: str,
    text: str,
    source_type: str,
    published_at: str | None,
    source_title: str | None,
    credibility_score: float | None,
) -> ExtractionPayload:
    """Typed, trimmed extraction hand-off. One constructor for all four crawlers."""
    return ExtractionPayload(
        rabbit_hole_id=rabbit_hole_id,
        source_id=source_id,
        url=url,
        text=text[:MAX_HANDOFF_TEXT_CHARS],
        source_type=source_type,
        published_at=published_at,
        source_title=source_title,
        credibility_score=credibility_score,
    )


def dispatch_extraction(payload: ExtractionPayload) -> str:
    """
    Send one source to the extraction queue (legacy, non-chord runs).

    Idempotent: the extraction task derives claim ids from the source id and the
    quoted span, so a duplicate dispatch rewrites the same claims instead of
    minting twins.
    """
    app.send_task(
        EXTRACTION_TASK_NAME,
        kwargs=dict(payload),
        queue="extraction",
    )
    log.info(
        "pipeline.extraction_dispatched",
        rabbit_hole_id=payload["rabbit_hole_id"],
        source_id=payload["source_id"],
        source_type=payload["source_type"],
        has_title=payload["source_title"] is not None,
        credibility_score=payload["credibility_score"],
    )
    return payload["source_id"]


def finish_crawl(
    rabbit_hole_id: str,
    payloads: list[ExtractionPayload],
    *,
    defer_extraction: bool,
) -> dict[str, Any]:
    """
    Close out one crawl task.

    Chord runs (``defer_extraction=True``) return their payloads so the chord
    callback can fan extraction out as a second chord - that is what makes the
    final contradiction pass happen after *every* extraction, not after every
    crawl. Legacy runs dispatch extraction themselves and arm the quiet-period
    finaliser instead.
    """
    if defer_extraction:
        log.info(
            "pipeline.crawl_deferred_to_chord", rabbit_hole_id=rabbit_hole_id, sources=len(payloads)
        )
    else:
        for payload in payloads:
            dispatch_extraction(payload)
        on_crawl_complete(rabbit_hole_id)

    _progress(rabbit_hole_id, "crawl", "completed", sources=len(payloads))
    return {
        "rabbit_hole_id": rabbit_hole_id,
        "sources_created": len(payloads),
        "extraction_payloads": payloads if defer_extraction else [],
    }


# ---------------------------------------------------------------------------
# Completion / failure marking
# ---------------------------------------------------------------------------


def mark_hole_complete(
    rabbit_hole_id: str,
    *,
    job_task_id: str | None = None,
    stats: dict[str, Any] | None = None,
) -> None:
    """Terminal state for a rabbit hole: status, job row, final WS event."""
    set_rabbit_hole_status(rabbit_hole_id, "completed")
    if job_task_id:
        _update_job(job_task_id, "completed", None)
    _progress(rabbit_hole_id, "pipeline", "completed", **(stats or {}))
    _clear_run_state(rabbit_hole_id)
    log.info(
        "pipeline.hole_completed",
        rabbit_hole_id=rabbit_hole_id,
        job_task_id=job_task_id,
        **(stats or {}),
    )


def mark_hole_failed(
    rabbit_hole_id: str,
    error: str,
    *,
    job_task_id: str | None = None,
    stage: str = "pipeline",
) -> None:
    """Terminal failure for a rabbit hole. Never raises: it runs on error paths."""
    message = error or "unknown error"
    try:
        set_rabbit_hole_status(rabbit_hole_id, "failed")
    except Exception as exc:
        log.error(
            "pipeline.mark_failed_db_error",
            rabbit_hole_id=rabbit_hole_id,
            error=str(exc),
            original_error=message,
        )
    if job_task_id:
        _update_job(job_task_id, "failed", message)
    publish_ws(
        rabbit_hole_id,
        {
            "type": "job_failed",
            "rabbit_hole_id": rabbit_hole_id,
            "payload": {"stage": stage, "error": message},
            "timestamp": _now_iso(),
        },
    )
    _clear_run_state(rabbit_hole_id)
    log.error("pipeline.hole_failed", rabbit_hole_id=rabbit_hole_id, stage=stage, error=message)


def mark_crawl_failed(
    rabbit_hole_id: str,
    *,
    task_id: str | None,
    error: str,
    chord_managed: bool | None = None,
) -> None:
    """
    Record a crawl that will not retry again.

    The job row is keyed by celery task id; crawls dispatched by
    ``expansion.expand_topic_task`` have no row of their own, so the WS event and
    the log are the visible signal, and ``mark_hole_failed`` closes the hole when
    the run is chord-managed (a failed chord header means the callback - and
    therefore completion - would never fire).
    """
    message = error or "unknown error"
    if task_id:
        _update_job(task_id, "failed", message)
    _progress(rabbit_hole_id, "crawl", "failed", error=message, task_id=task_id)
    log.error(
        "pipeline.crawl_failed", rabbit_hole_id=rabbit_hole_id, task_id=task_id, error=message
    )

    managed = _is_chord_managed(rabbit_hole_id) if chord_managed is None else chord_managed
    if managed:
        mark_hole_failed(
            rabbit_hole_id,
            f"crawl task failed: {message}",
            job_task_id=_run_job_task_id(rabbit_hole_id),
            stage="crawl",
        )


def _update_job(task_id: str, status: str, error: str | None) -> None:
    """Job-row update that cannot take a pipeline stage down with it."""
    try:
        update_job_status(task_id, status, error)
    except Exception as exc:
        log.error("pipeline.job_update_failed", task_id=task_id, status=status, error=str(exc))


# ---------------------------------------------------------------------------
# Run state (Redis): chord flag, job id, activity clock, budget counters
# ---------------------------------------------------------------------------


def _is_chord_managed(rabbit_hole_id: str) -> bool:
    """
    True when this hole's run is driven by :func:`run_pipeline`.

    On a Redis failure the answer is ``False`` (treat it as a legacy run) so the
    quiet finaliser still closes the hole; the worst case is one extra
    contradiction pass, which is idempotent, rather than a hole that never
    finishes.
    """
    try:
        raw = _get_redis().get(_key("chord_managed", rabbit_hole_id))
    except redis.RedisError as exc:
        log.error("pipeline.run_state_unavailable", rabbit_hole_id=rabbit_hole_id, error=str(exc))
        return False
    if raw is None:
        return False
    return (raw.decode() if isinstance(raw, bytes) else str(raw)) == "1"


def _run_job_task_id(rabbit_hole_id: str) -> str | None:
    try:
        raw = _get_redis().get(_key("job_task_id", rabbit_hole_id))
    except redis.RedisError as exc:
        log.error("pipeline.job_id_read_failed", rabbit_hole_id=rabbit_hole_id, error=str(exc))
        return None
    if raw is None:
        return None
    return raw.decode() if isinstance(raw, bytes) else str(raw)


def _arm_run_state(rabbit_hole_id: str, job_task_id: str | None) -> None:
    try:
        client = _get_redis()
        pipe = client.pipeline()
        pipe.delete(_key("crawl_dispatched", rabbit_hole_id))
        pipe.delete(_key("cost_usd", rabbit_hole_id))
        pipe.delete(_key("activity", rabbit_hole_id))
        pipe.delete(_key("finaliser_lock", rabbit_hole_id))
        pipe.set(_key("chord_managed", rabbit_hole_id), "1", ex=RUN_STATE_TTL_SECONDS)
        if job_task_id:
            pipe.set(_key("job_task_id", rabbit_hole_id), job_task_id, ex=RUN_STATE_TTL_SECONDS)
        pipe.execute()
    except redis.RedisError as exc:
        log.error("pipeline.run_state_arm_failed", rabbit_hole_id=rabbit_hole_id, error=str(exc))


def _clear_run_state(rabbit_hole_id: str) -> None:
    try:
        client = _get_redis()
        for kind in ("chord_managed", "job_task_id", "activity", "finaliser_lock"):
            client.delete(_key(kind, rabbit_hole_id))
    except redis.RedisError as exc:
        log.error("pipeline.run_state_clear_failed", rabbit_hole_id=rabbit_hole_id, error=str(exc))


def _touch_activity(rabbit_hole_id: str) -> None:
    try:
        _get_redis().set(_key("activity", rabbit_hole_id), time.time(), ex=QUIET_PERIOD_SECONDS * 4)
    except redis.RedisError as exc:
        log.error("pipeline.activity_touch_failed", rabbit_hole_id=rabbit_hole_id, error=str(exc))


def _last_activity(rabbit_hole_id: str) -> float | None:
    try:
        raw = _get_redis().get(_key("activity", rabbit_hole_id))
    except redis.RedisError as exc:
        log.error("pipeline.activity_read_failed", rabbit_hole_id=rabbit_hole_id, error=str(exc))
        return None
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Legacy path: quiet-period finaliser
# ---------------------------------------------------------------------------


def on_crawl_complete(rabbit_hole_id: str) -> None:
    """A legacy crawl finished (and already dispatched its extractions)."""
    if _is_chord_managed(rabbit_hole_id):
        return
    _arm_quiet_finaliser(rabbit_hole_id)


def on_crawl_skipped(rabbit_hole_id: str, *, source_type: str, reason: str) -> None:
    """
    A crawler declined to run (missing credentials, quota exhausted).

    Distinct from a failure: the run is still expected to finish, so this only
    reports. Chord runs need nothing else - the crawl returns zero payloads and
    the chord callback carries on; legacy runs re-arm the quiet finaliser so the
    hole is not left open by the skip itself.
    """
    _progress(rabbit_hole_id, "crawl", "skipped", source_type=source_type, reason=reason)
    log.warning(
        "pipeline.crawl_skipped",
        rabbit_hole_id=rabbit_hole_id,
        source_type=source_type,
        reason=reason,
    )
    if not _is_chord_managed(rabbit_hole_id):
        _arm_quiet_finaliser(rabbit_hole_id)


def on_extraction_complete(
    rabbit_hole_id: str,
    *,
    source_id: str,
    claims: int,
    dropped: int = 0,
) -> None:
    """
    Called by the extraction tail for every source it finished.

    In a chord run this only reports progress - the extraction chord callback
    owns the single contradiction pass. In a legacy run it refreshes the activity
    clock and makes sure exactly one deferred finaliser is armed.
    """
    _progress(
        rabbit_hole_id,
        "extraction",
        "source_completed",
        source_id=source_id,
        claims=claims,
        dropped=dropped,
    )
    log.info(
        "pipeline.extraction_complete",
        rabbit_hole_id=rabbit_hole_id,
        source_id=source_id,
        claims=claims,
        dropped=dropped,
    )
    if _is_chord_managed(rabbit_hole_id):
        return
    _arm_quiet_finaliser(rabbit_hole_id)


def _arm_quiet_finaliser(rabbit_hole_id: str) -> None:
    """Refresh the activity clock and arm at most one deferred finaliser."""
    _touch_activity(rabbit_hole_id)
    try:
        acquired = _get_redis().set(
            _key("finaliser_lock", rabbit_hole_id),
            str(time.time()),
            ex=QUIET_PERIOD_SECONDS * 2,
            nx=True,
        )
    except redis.RedisError as exc:
        log.error(
            "pipeline.finaliser_arm_failed",
            rabbit_hole_id=rabbit_hole_id,
            error=str(exc),
            hint="the stuck-job sweeper will close this hole instead",
        )
        return
    if not acquired:
        return
    app.send_task(
        FINALIZE_WHEN_QUIET_TASK_NAME,
        kwargs={"rabbit_hole_id": rabbit_hole_id, "deferrals": 0},
        queue="crawl",
        countdown=QUIET_PERIOD_SECONDS,
    )
    log.info(
        "pipeline.finaliser_armed", rabbit_hole_id=rabbit_hole_id, in_seconds=QUIET_PERIOD_SECONDS
    )


# ---------------------------------------------------------------------------
# The DAG
# ---------------------------------------------------------------------------


def run_pipeline(
    rabbit_hole_id: str,
    topic: str,
    depth: int,
    source_types: list[str],
    *,
    job_task_id: str | None = None,
) -> None:
    """
    Expand ``topic``, fan the crawls out as a chord, and close the hole once.

    Called by the ``run_pipeline_task`` wrapper (which supplies its own task id so
    the job row can be terminated) or directly from a management script.

    Failure is terminal and visible: if expansion yields nothing, the budget is
    spent, or no crawl can be enqueued, the hole is marked failed with the reason
    rather than left pending.
    """
    started = time.monotonic()
    selected = [str(s).strip().lower() for s in (source_types or []) if str(s).strip()]
    unknown = [s for s in selected if s not in CRAWL_TASK_BY_SOURCE_TYPE]
    if unknown:
        mark_hole_failed(
            rabbit_hole_id,
            f"unknown source types: {', '.join(sorted(unknown))}",
            job_task_id=job_task_id,
            stage="expansion",
        )
        return
    if not selected:
        selected = ["article"]

    log.info(
        "pipeline.start",
        rabbit_hole_id=rabbit_hole_id,
        topic=topic,
        depth=depth,
        source_types=selected,
        job_task_id=job_task_id,
        max_cost_usd=MAX_COST_PER_RABBIT_HOLE,
        crawl_budget=crawl_budget(depth),
    )
    set_rabbit_hole_status(rabbit_hole_id, "running")
    _arm_run_state(rabbit_hole_id, job_task_id)
    _touch_activity(rabbit_hole_id)
    _progress(rabbit_hole_id, "expansion", "running")

    try:
        expansion = expand_topic(topic, selected)
    except PipelineError as exc:
        mark_hole_failed(rabbit_hole_id, str(exc), job_task_id=job_task_id, stage="expansion")
        return

    total_cost = record_cost(rabbit_hole_id, expansion.cost_usd)
    _progress(
        rabbit_hole_id,
        "expansion",
        "completed",
        search_angles=len(expansion.angles),
        cost_usd=round(expansion.cost_usd, 4),
        total_cost_usd=round(total_cost, 4),
    )
    if not expansion.angles:
        mark_hole_failed(
            rabbit_hole_id,
            "query expansion returned no usable search angles",
            job_task_id=job_task_id,
            stage="expansion",
        )
        return

    failed_errback = app.signature(
        MARK_FAILED_TASK_NAME,
        kwargs={"rabbit_hole_id": rabbit_hole_id, "reason": "crawl task failed", "stage": "crawl"},
    ).set(queue="crawl")

    crawl_signatures = []
    for angle in expansion.angles:
        if not reserve_crawl_slot(rabbit_hole_id, depth):
            break
        crawl_signatures.append(
            app.signature(
                CRAWL_TASK_BY_SOURCE_TYPE[angle.source_type],
                kwargs={
                    "rabbit_hole_id": rabbit_hole_id,
                    "query": angle.query,
                    "depth": depth,
                    "defer_extraction": True,
                },
            ).set(queue="crawl", link_error=failed_errback)
        )

    if not crawl_signatures:
        mark_hole_failed(
            rabbit_hole_id,
            "no crawl task could be enqueued (crawl budget or cost ceiling reached)",
            job_task_id=job_task_id,
            stage="crawl",
        )
        return

    _progress(
        rabbit_hole_id,
        "crawl",
        "running",
        crawl_tasks=len(crawl_signatures),
        budget=crawl_budget(depth),
    )
    callback = app.signature(
        EXTRACTION_FANOUT_TASK_NAME,
        kwargs={
            "rabbit_hole_id": rabbit_hole_id,
            "topic": topic,
            "depth": depth,
            "job_task_id": job_task_id,
        },
    )
    chord(group(crawl_signatures))(callback)
    log.info(
        "pipeline.crawls_dispatched",
        rabbit_hole_id=rabbit_hole_id,
        crawl_tasks=len(crawl_signatures),
        budget=crawl_budget(depth),
        elapsed_ms=int((time.monotonic() - started) * 1000),
    )


def _dispatch_tail(rabbit_hole_id: str, *, job_task_id: str | None, **stats: Any) -> None:
    """
    contradiction → timeline → mark_hole_complete, with a failure errback on both.

    Every signature is *immutable*: inside a chain Celery passes the previous
    result positionally, and ``contradiction_task(rabbit_hole_id)`` /
    ``timeline_task(rabbit_hole_id)`` already bind ``rabbit_hole_id`` as their
    first argument - without ``immutable`` that is an immediate
    ``TypeError: got multiple values for argument 'rabbit_hole_id'``. Their real
    input is the hole id in kwargs, not the previous stage's return value.

    Contradiction and timeline are idempotent (``CHECKED`` edges, ``MERGE``d
    events), so re-running the tail after a partial failure is safe.
    """
    failed_errback = app.signature(
        MARK_FAILED_TASK_NAME,
        kwargs={
            "rabbit_hole_id": rabbit_hole_id,
            "reason": "tail stage failed",
            "stage": "contradiction",
        },
    ).set(queue="contradiction")

    contradiction_sig = app.signature(
        CONTRADICTION_TASK_NAME, kwargs={"rabbit_hole_id": rabbit_hole_id}, immutable=True
    ).set(queue="contradiction", link_error=failed_errback)
    timeline_sig = app.signature(
        TIMELINE_TASK_NAME, kwargs={"rabbit_hole_id": rabbit_hole_id}, immutable=True
    ).set(queue="extraction", link_error=failed_errback)
    complete_sig = app.signature(
        MARK_COMPLETE_TASK_NAME,
        kwargs={"rabbit_hole_id": rabbit_hole_id, "job_task_id": job_task_id, "stats": dict(stats)},
        immutable=True,
    )

    chain(contradiction_sig, timeline_sig, complete_sig).apply_async()
    log.info(
        "pipeline.tail_dispatched",
        rabbit_hole_id=rabbit_hole_id,
        job_task_id=job_task_id,
        **stats,
    )


# ---------------------------------------------------------------------------
# Celery tasks (thin wrappers - the control flow above stays plain Python)
# ---------------------------------------------------------------------------


@app.task(bind=True, name=RUN_PIPELINE_TASK_NAME)
def run_pipeline_task(
    self,
    rabbit_hole_id: str,
    topic: str,
    depth: int = 2,
    source_types: list[str] | None = None,
) -> dict[str, Any]:
    """Orchestrator entry point. Idempotent on retry: a second run re-expands and
    re-crawls into the same deterministic source/claim ids."""
    try:
        run_pipeline(
            rabbit_hole_id,
            topic,
            depth,
            list(source_types or ["article"]),
            job_task_id=self.request.id,
        )
    except SoftTimeLimitExceeded as exc:
        mark_hole_failed(
            rabbit_hole_id, f"orchestrator soft time limit: {exc}", job_task_id=self.request.id
        )
        raise
    except Exception as exc:
        mark_hole_failed(
            rabbit_hole_id, f"orchestrator crashed: {exc}", job_task_id=self.request.id
        )
        raise
    return {"rabbit_hole_id": rabbit_hole_id, "status": "dispatched"}


@app.task(bind=True, name=EXTRACTION_FANOUT_TASK_NAME, ignore_result=True)
def extraction_fanout_task(
    self,
    crawl_results: list[dict[str, Any]] | None,
    *,
    rabbit_hole_id: str,
    topic: str = "",
    depth: int = 2,
    job_task_id: str | None = None,
) -> None:
    """
    Chord callback after every crawl succeeded: fan extraction out as a chord.

    Runs exactly once per hole. If no crawl produced a source the hole is closed
    here (contradiction on zero claims is a wasted LLM pass, but completion still
    has to happen).
    """
    payloads: list[ExtractionPayload] = []
    for result in crawl_results or []:
        if not isinstance(result, dict):
            log.error(
                "pipeline.bad_crawl_result",
                rabbit_hole_id=rabbit_hole_id,
                result=repr(result)[:200],
            )
            continue
        for payload in result.get("extraction_payloads") or []:
            if isinstance(payload, dict) and payload.get("source_id") and payload.get("text"):
                payloads.append(payload)  # type: ignore[arg-type]

    log.info(
        "pipeline.crawls_complete",
        rabbit_hole_id=rabbit_hole_id,
        crawl_tasks=len(crawl_results or []),
        sources=len(payloads),
    )
    _progress(rabbit_hole_id, "crawl", "completed", sources=len(payloads))

    if not payloads:
        log.warning("pipeline.no_sources", rabbit_hole_id=rabbit_hole_id, topic=topic)
        _dispatch_tail(rabbit_hole_id, job_task_id=job_task_id, sources=0)
        return

    failed_errback = app.signature(
        MARK_FAILED_TASK_NAME,
        kwargs={
            "rabbit_hole_id": rabbit_hole_id,
            "reason": "extraction task failed",
            "stage": "extraction",
        },
    ).set(queue="extraction")

    extraction_signatures = [
        app.signature(EXTRACTION_TASK_NAME, kwargs=dict(payload)).set(
            queue="extraction", link_error=failed_errback
        )
        for payload in payloads
    ]
    _progress(rabbit_hole_id, "extraction", "running", sources=len(extraction_signatures))
    chord(group(extraction_signatures))(
        app.signature(
            FINALIZE_HOLE_TASK_NAME,
            kwargs={
                "rabbit_hole_id": rabbit_hole_id,
                "topic": topic,
                "depth": depth,
                "job_task_id": job_task_id,
            },
        )
    )


@app.task(bind=True, name=FINALIZE_HOLE_TASK_NAME, ignore_result=True)
def finalize_hole_task(
    self,
    extraction_results: list[dict[str, Any]] | None,
    *,
    rabbit_hole_id: str,
    topic: str = "",
    depth: int = 2,
    job_task_id: str | None = None,
) -> None:
    """Chord callback after every extraction succeeded: run the tail once."""
    claims = 0
    for result in extraction_results or []:
        if isinstance(result, dict) and isinstance(result.get("claims"), int):
            claims += int(result["claims"])
    log.info(
        "pipeline.extractions_complete",
        rabbit_hole_id=rabbit_hole_id,
        sources=len(extraction_results or []),
        claims=claims,
        topic=topic,
        depth=depth,
    )
    _progress(
        rabbit_hole_id,
        "extraction",
        "completed",
        sources=len(extraction_results or []),
        claims=claims,
    )
    _dispatch_tail(
        rabbit_hole_id,
        job_task_id=job_task_id,
        sources=len(extraction_results or []),
        claims=claims,
    )


@app.task(bind=True, name=FINALIZE_WHEN_QUIET_TASK_NAME, ignore_result=True)
def finalize_when_quiet_task(self, rabbit_hole_id: str, deferrals: int = 0) -> None:
    """
    Legacy-run finaliser: wait for a quiet period, then run the tail once.

    Bounded: after ``MAX_QUIET_DEFERRALS`` deferrals it fires anyway and says so,
    so a hole that keeps trickling can never postpone completion indefinitely.
    """
    last = _last_activity(rabbit_hole_id)
    quiet_for = (time.time() - last) if last is not None else None

    if (
        quiet_for is not None
        and quiet_for < QUIET_PERIOD_SECONDS
        and deferrals < MAX_QUIET_DEFERRALS
    ):
        app.send_task(
            FINALIZE_WHEN_QUIET_TASK_NAME,
            kwargs={"rabbit_hole_id": rabbit_hole_id, "deferrals": deferrals + 1},
            queue="crawl",
            countdown=QUIET_PERIOD_SECONDS,
        )
        log.info(
            "pipeline.finaliser_deferred",
            rabbit_hole_id=rabbit_hole_id,
            quiet_for_seconds=round(quiet_for, 1),
            deferrals=deferrals + 1,
        )
        return

    log.warning(
        "pipeline.finaliser_fired",
        rabbit_hole_id=rabbit_hole_id,
        quiet_for_seconds=None if quiet_for is None else round(quiet_for, 1),
        deferrals=deferrals,
        reason="quiet period reached or deferral cap hit",
    )
    _clear_run_state(rabbit_hole_id)
    _dispatch_tail(rabbit_hole_id, job_task_id=_run_job_task_id(rabbit_hole_id))


@app.task(name=MARK_COMPLETE_TASK_NAME, ignore_result=True)
def mark_hole_complete_task(
    rabbit_hole_id: str,
    job_task_id: str | None = None,
    stats: dict[str, Any] | None = None,
) -> None:
    """Terminal success. Safe to call twice."""
    mark_hole_complete(rabbit_hole_id, job_task_id=job_task_id, stats=stats)


@app.task(name=MARK_FAILED_TASK_NAME, ignore_result=True)
def mark_hole_failed_task(
    *errback_args: Any,
    rabbit_hole_id: str | None = None,
    reason: str = "pipeline stage failed",
    stage: str = "pipeline",
) -> None:
    """
    ``link_error`` handler for crawl / extraction / tail signatures.

    Celery calls an errback with ``(task_id, exc, traceback)`` positionally; they
    are absorbed by ``*errback_args`` so the bound kwargs always arrive intact.
    """
    if not rabbit_hole_id:
        log.error("pipeline.errback_without_hole", reason=reason, args=repr(errback_args)[:300])
        return
    detail = f"{reason}: {errback_args[1]}" if len(errback_args) > 1 else reason
    mark_hole_failed(
        rabbit_hole_id, detail, job_task_id=_run_job_task_id(rabbit_hole_id), stage=stage
    )


@worker_process_shutdown.connect
def _on_worker_process_shutdown(sender: Any, **kwargs: Any) -> None:
    """Drop the Redis handle on worker shutdown so a fork never inherits a socket."""
    global _redis
    if _redis is not None:
        try:
            _redis.close()
        except redis.RedisError as exc:
            log.error("pipeline.redis_close_failed", error=str(exc))
        finally:
            _redis = None
