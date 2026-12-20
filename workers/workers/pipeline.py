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

Audit fixes (P1-P20 producer side, M6)
--------------------------------------
* **P1 — no errback, no recovery.** ``run_pipeline_task`` is dispatched with a
  ``link_error`` (:func:`dispatch_run_pipeline`) *and* ``celery_app`` closes the
  hole from the ``task_failure`` signal, and the sweeper reconciles holes by job
  state instead of only by ``status = 'running'``.
* **P2 — chord bodies have errbacks.** ``extraction_fanout_task``,
  ``finalize_hole_task`` and ``mark_hole_complete_task`` are all dispatched with
  ``link_error``, so a body failure reaches a terminal state.
* **P3 — run epoch.** Every dispatch mints a ``run_id``; every status write
  carries it, and ``set_rabbit_hole_status`` refuses a write from a superseded
  run and refuses to move a terminal state to a different terminal state.
* **P4 — heartbeat.** :func:`heartbeat` is refreshed while a stage is alive and
  the sweeper vetoes a job whose heartbeat is fresh.
* **P6 — an incomplete header fails the hole.** ``finalize_hole_task`` knows how
  many extractions it expects and fails the hole when the header result set is
  short or empty instead of reporting ``sources=0`` and completing.
* **P8 — fail closed, and always arm a finaliser.** ``_is_chord_managed``
  assumes chord-managed when Redis is unreadable, the cost guard refuses to
  overspend when it cannot read the spend, and the quiet finaliser is armed at
  crawl time regardless of which path dispatched the run.
* **P9 — read before clear.** The legacy finaliser reads the job task id *before*
  ``_clear_run_state`` deletes it.
* **P10 — the flag is per run.** ``chord_managed`` stores the run id, and
  entity expansion arms its own finaliser (:func:`arm_quiet_finaliser`).
* **P15 — dispatch is checked.** Every dispatch goes through :func:`_dispatch`,
  which verifies the task is registered in this app and sets ``expires``.
* **P17 — idempotent runs.** :func:`derive_idempotency_key` plus a Redis run lock
  make a duplicate dispatch a no-op, and the job row is written before the work
  is enqueued.
* **P18 — atomic budget counters.** ``INCRBYFLOAT``/``INCR`` and their
  ``EXPIRE`` travel in one ``MULTI``; ``_clear_run_state`` deletes the budget
  keys too, so a crash cannot leave a TTL-less counter behind.
* **P19 — batched WS publishes.** Extraction publishes its ``node_added``
  events in batches (``publish_ws_batch``) instead of one blocking round trip
  per claim.

Idempotency
-----------
Every stage is safe to run twice, which is what makes the chord callbacks,
``autoretry`` and the quiet finaliser safe:

* source ids are ``uuid5("rhm:source:{hole}:{url}")`` and ``insert_source``
  upserts on ``(rabbit_hole_id, url)`` - a re-crawl updates, never duplicates;
* claim ids are ``uuid5`` over ``(source_id, span_start, span_end, span_text)``
  and the graph step uses ``MERGE`` - a retried extraction rewrites the same
  nodes;
* contradiction claims a pair atomically before adjudicating it and skips pairs
  it has already judged;
* timeline ``MERGE``s events by their deterministic id;
* ``mark_hole_complete`` / ``mark_hole_failed`` are conditional status writes, so
  the second caller is a no-op rather than a state regression;
* the crawl-budget counter is a Redis ``INCR`` and the quiet finaliser holds a
  ``SET NX`` lock, so neither double-fires under concurrent workers.

Nothing here touches the network at import time: the Redis client is created
lazily and the Celery app is the only import-time side effect.
"""

from __future__ import annotations

import json
import os
import time
import uuid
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
from workers.celery_app import (
    HEARTBEAT_KEY_PREFIX,
    HEARTBEAT_TTL_SECONDS,
    app,
)
from workers.utils.db import (
    run_id_key,
    set_rabbit_hole_status,
    update_job_status,
    upsert_job_row,
)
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

# --- dispatch (P15) --------------------------------------------------------
#: How long a queued task may sit in the broker before it is discarded. A task
#: that has been waiting an hour is working from a stale world (the hole has been
#: swept, the sources are gone), so it must not run late and rewrite state.
DISPATCH_EXPIRES_SECONDS: Final[int] = int(
    os.environ.get("PIPELINE_TASK_EXPIRES_SECONDS", str(2 * 3600))
)

# --- idempotency (P17) -----------------------------------------------------
IDEMPOTENCY_BUCKET_SECONDS: Final[int] = int(
    os.environ.get("PIPELINE_IDEMPOTENCY_BUCKET_SECONDS", str(600))
)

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
# Heartbeat (P4)
# ---------------------------------------------------------------------------


def heartbeat(celery_task_id: str | None) -> None:
    """
    Refresh this stage's liveness key (P4).

    The sweeper treats a *stale job row with a fresh heartbeat* as alive, so a
    legitimately slow extraction is never failed out from under itself. Best
    effort: a Redis blip just means the sweeper falls back to its (generously
    derived) age threshold.
    """
    if not celery_task_id:
        return
    try:
        _get_redis().set(
            f"{HEARTBEAT_KEY_PREFIX}{celery_task_id}", _now_iso(), ex=HEARTBEAT_TTL_SECONDS
        )
    except redis.RedisError as exc:
        log.warning("pipeline.heartbeat_failed", celery_task_id=celery_task_id, error=str(exc))


# ---------------------------------------------------------------------------
# Dispatch (P15)
# ---------------------------------------------------------------------------


def _task_registered(name: str) -> bool:
    """True when this app knows ``name`` (P15 — no blind dispatch by string)."""
    if name in app.tasks:
        return True
    try:
        app.loader.import_default_modules()
    except Exception as exc:  # pragma: no cover - import failure is fatal elsewhere
        log.error("pipeline.task_import_failed", task=name, error=str(exc))
    return name in app.tasks


def _dispatch(
    name: str,
    *,
    kwargs: dict[str, Any],
    queue: str,
    countdown: int | None = None,
    link_error: Any = None,
) -> str | None:
    """
    Dispatch a task by name, checked and bounded.

    P15: a name is verified against the registry first. A worker running an older
    image **silently drops** an unknown task name — it logs ``Received unregistered
    task`` and acks it, so the chord never completes and the hole hangs with
    nothing to show for it. Checking here turns that silent drop into a loud
    error at the producer, where the operator can see it.

    ``expires`` bounds the queue lifetime: a task that has waited longer than
    ``DISPATCH_EXPIRES_SECONDS`` is discarded by the worker instead of running
    against state that has moved on.
    """
    if not _task_registered(name):
        log.error(
            "pipeline.dispatch_unregistered_task",
            task=name,
            queue=queue,
            hint="the producer and the worker images disagree; an older worker "
            "would silently drop this task name",
        )
        return None
    result = app.send_task(
        name,
        kwargs=kwargs,
        queue=queue,
        countdown=countdown,
        expires=DISPATCH_EXPIRES_SECONDS,
        link_error=link_error,
    )
    return str(result.id) if result is not None and result.id else None


def _signature(
    name: str,
    *,
    kwargs: dict[str, Any],
    queue: str,
    immutable: bool = False,
    link_error: Any = None,
) -> Any:
    """Build a checked, expiring signature (P15)."""
    if not _task_registered(name):
        log.error(
            "pipeline.dispatch_unregistered_task",
            task=name,
            queue=queue,
            hint="an older worker image would silently drop this task name",
        )
    return app.signature(name, kwargs=kwargs, immutable=immutable).set(
        queue=queue, expires=DISPATCH_EXPIRES_SECONDS, link_error=link_error
    )


def _errback(
    rabbit_hole_id: str,
    reason: str,
    stage: str,
    *,
    run_id: str | None,
    queue: str,
) -> Any:
    """The ``link_error`` signature used by every dispatch in this module."""
    return _signature(
        MARK_FAILED_TASK_NAME,
        kwargs={
            "rabbit_hole_id": rabbit_hole_id,
            "reason": reason,
            "stage": stage,
            "run_id": run_id,
        },
        queue=queue,
    )


# ---------------------------------------------------------------------------
# Cost / scale guard (P8, P18)
# ---------------------------------------------------------------------------


def crawl_budget(depth: int) -> int:
    """Maximum number of crawl tasks one rabbit hole may dispatch."""
    bounded = max(1, min(int(depth), 5))
    return min(CRAWL_BUDGET_HARD_CAP, CRAWL_BUDGET_BASE + CRAWL_BUDGET_PER_DEPTH * bounded)


def _read_cost(rabbit_hole_id: str) -> float | None:
    """Spend recorded for this hole, or ``None`` when it cannot be read (P8)."""
    try:
        raw = _get_redis().get(_key("cost_usd", rabbit_hole_id))
    except redis.RedisError as exc:
        log.error("pipeline.cost_read_failed", rabbit_hole_id=rabbit_hole_id, error=str(exc))
        return None
    try:
        return float(raw) if raw is not None else 0.0
    except (TypeError, ValueError):
        log.error("pipeline.cost_corrupt", rabbit_hole_id=rabbit_hole_id, value=str(raw))
        return None


def record_cost(rabbit_hole_id: str, usd: float) -> float:
    """
    Add ``usd`` to the hole's running spend and return the new total.

    P18: the counter and its TTL travel in one ``MULTI``. ``INCRBYFLOAT`` then a
    separate ``EXPIRE`` leaks a TTL-less key forever if the process dies in
    between, and an immortal ``cost_usd`` key outlives the hole it describes.
    """
    if usd <= 0:
        return spent_cost(rabbit_hole_id)
    try:
        client = _get_redis()
        key = _key("cost_usd", rabbit_hole_id)
        pipe = client.pipeline(transaction=True)
        pipe.incrbyfloat(key, round(float(usd), 6))
        pipe.expire(key, RUN_STATE_TTL_SECONDS)
        total, _ = pipe.execute()
        return float(total)
    except redis.RedisError as exc:
        log.error(
            "pipeline.cost_guard_unavailable",
            rabbit_hole_id=rabbit_hole_id,
            error=str(exc),
            hint="spend accounting degraded; the guard now refuses to overspend "
            "rather than assuming zero spend (P8)",
        )
        return spent_cost(rabbit_hole_id)


def spent_cost(rabbit_hole_id: str) -> float:
    """Spend recorded for this hole so far (0.0 when unknown — display only)."""
    value = _read_cost(rabbit_hole_id)
    return 0.0 if value is None else value


def cost_exhausted(rabbit_hole_id: str) -> bool:
    """
    True when the hole may not spend any more.

    **Fails closed** (P8): an unreadable counter is treated as exhausted, because
    the alternative — assuming zero spend on a Redis error — is precisely how a
    broken cache becomes an unbounded bill.
    """
    value = _read_cost(rabbit_hole_id)
    if value is None:
        log.error(
            "pipeline.cost_guard_fail_closed",
            rabbit_hole_id=rabbit_hole_id,
            action="refusing further spend while the counter is unreadable",
        )
        return True
    return value >= MAX_COST_PER_RABBIT_HOLE


def reserve_crawl_slot(rabbit_hole_id: str, depth: int) -> bool:
    """
    Take one crawl slot for this hole, or refuse.

    Two independent ceilings: the per-depth crawl count (a runaway expansion
    never gets to enqueue 50 crawls) and ``MAX_COST_PER_RABBIT_HOLE``. Redis
    ``INCR`` makes the reservation atomic, so parallel workers cannot race past
    the budget.

    If Redis is down the guard now fails **closed** (P8): it refuses to dispatch.
    Failing open meant an unavailable cache silently disabled the only spend
    ceiling in the system. The refusal is loud and the hole is failed with a
    reason instead of quietly overspending.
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
        pipe = client.pipeline(transaction=True)
        pipe.incr(key)
        pipe.expire(key, RUN_STATE_TTL_SECONDS)
        dispatched, _ = pipe.execute()
        dispatched = int(dispatched)
    except (redis.RedisError, ValueError, TypeError) as exc:
        log.error(
            "pipeline.crawl_guard_fail_closed",
            rabbit_hole_id=rabbit_hole_id,
            error=str(exc),
            hint="crawl budget could not be reserved; refusing to dispatch (P8)",
        )
        return False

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
    if isinstance(score, bool) or not isinstance(score, int | float):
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
    verified span, so a duplicate dispatch rewrites the same claims instead of
    minting twins.
    """
    task_id = _dispatch(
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
        task_id=task_id,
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

    The finaliser is armed on **both** paths (P8): the chord's unlock can be lost
    with a Redis flush, and a hole with no armed finaliser stalls forever.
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
    run_id: str | None = None,
) -> None:
    """
    Terminal state for a rabbit hole: status, job row, final WS event.

    The status write is conditional (P3): a superseded run cannot complete a hole
    the current run is still working on, and a hole that already failed stays
    failed rather than flipping to ``completed``.
    """
    applied = set_rabbit_hole_status(rabbit_hole_id, "completed", run_id=run_id)
    if job_task_id:
        _update_job(job_task_id, "completed", None)
    if applied:
        _progress(rabbit_hole_id, "pipeline", "completed", **(stats or {}))
        _clear_run_state(rabbit_hole_id)
    log.info(
        "pipeline.hole_completed",
        rabbit_hole_id=rabbit_hole_id,
        job_task_id=job_task_id,
        run_id=run_id,
        applied=applied,
        **(stats or {}),
    )


def mark_hole_failed(
    rabbit_hole_id: str,
    error: str,
    *,
    job_task_id: str | None = None,
    stage: str = "pipeline",
    run_id: str | None = None,
) -> None:
    """Terminal failure for a rabbit hole. Never raises: it runs on error paths."""
    message = error or "unknown error"
    applied = False
    try:
        applied = set_rabbit_hole_status(rabbit_hole_id, "failed", run_id=run_id)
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
    if applied:
        _clear_run_state(rabbit_hole_id)
    log.error(
        "pipeline.hole_failed",
        rabbit_hole_id=rabbit_hole_id,
        stage=stage,
        error=message,
        run_id=run_id,
        applied=applied,
    )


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
            run_id=_current_run_id(rabbit_hole_id),
        )


def _update_job(task_id: str, status: str, error: str | None) -> None:
    """Job-row update that cannot take a pipeline stage down with it."""
    try:
        update_job_status(task_id, status, error)
    except Exception as exc:
        log.error("pipeline.job_update_failed", task_id=task_id, status=status, error=str(exc))


# ---------------------------------------------------------------------------
# Run state (Redis): run epoch, chord flag, job id, activity clock, budgets
# ---------------------------------------------------------------------------


def _is_chord_managed(rabbit_hole_id: str) -> bool:
    """
    True when this hole's run is driven by :func:`run_pipeline`.

    **Fails closed** (P8): an unreadable run state is treated as chord-managed.
    Assuming "legacy" on a Redis error meant the quiet finaliser ran an extra
    contradiction pass on a chord run whose unlock was about to fire - and, worse,
    a lost chord unlock was indistinguishable from a legacy run. With the
    finaliser now armed unconditionally at crawl time, guessing "managed" is the
    safe direction: the tail is deduplicated per run, so the extra arm costs
    nothing.
    """
    try:
        raw = _get_redis().get(_key("chord_managed", rabbit_hole_id))
    except redis.RedisError as exc:
        log.error(
            "pipeline.run_state_unavailable",
            rabbit_hole_id=rabbit_hole_id,
            error=str(exc),
            action="assuming chord-managed (fail closed)",
        )
        return True
    if raw is None:
        return False
    value = raw.decode() if isinstance(raw, bytes) else str(raw)
    # Per-run flag (P10): the value is the run id that owns the chord, so an
    # entity expansion on a live hole cannot be mistaken for the run's own tail.
    return value not in ("", "0")


def _current_run_id(rabbit_hole_id: str) -> str | None:
    """The run epoch currently armed for this hole (P3)."""
    try:
        raw = _get_redis().get(run_id_key(rabbit_hole_id))
    except redis.RedisError as exc:
        log.error("pipeline.run_id_read_failed", rabbit_hole_id=rabbit_hole_id, error=str(exc))
        return None
    if raw is None:
        return None
    return raw.decode() if isinstance(raw, bytes) else str(raw)


def _run_job_task_id(rabbit_hole_id: str) -> str | None:
    try:
        raw = _get_redis().get(_key("job_task_id", rabbit_hole_id))
    except redis.RedisError as exc:
        log.error("pipeline.job_id_read_failed", rabbit_hole_id=rabbit_hole_id, error=str(exc))
        return None
    if raw is None:
        return None
    return raw.decode() if isinstance(raw, bytes) else str(raw)


def derive_idempotency_key(
    rabbit_hole_id: str,
    topic: str,
    *,
    user_key: str = "",
    bucket_seconds: int | None = None,
) -> str:
    """
    A deterministic key for "the same run request" (P17).

    Derived from ``user + topic + time bucket`` when the client does not supply
    one, so a double-clicked "explore" button, an HTTP retry, or a redelivered
    dispatch collapses onto one run instead of two that race each other through
    the same hole.
    """
    bucket = int(IDEMPOTENCY_BUCKET_SECONDS if bucket_seconds is None else bucket_seconds)
    window = int(time.time() // max(1, bucket))
    digest = f"rhm:run:{rabbit_hole_id}:{user_key.strip().lower()}:{topic.strip().lower()}:{window}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, digest))


def _acquire_idempotency(rabbit_hole_id: str, idempotency_key: str) -> bool:
    """
    True when this run request has not been processed before (P17).

    ``SET NX`` on a key derived from the idempotency key: a double-clicked
    "explore", an HTTP retry, or a redelivered orchestrator message collapses onto
    one run instead of two that race through the same hole. The marker outlives
    the run (``RUN_STATE_TTL_SECONDS``) and is *not* deleted by
    ``_clear_run_state`` — otherwise a duplicate that arrives just after the first
    run finished would start a second one, which is precisely the window P17 is
    about. A genuinely new request gets a new key from
    :func:`derive_idempotency_key` (the time bucket moves on).

    On a Redis error the run proceeds: the stage-level idempotency (deterministic
    ids, ``MERGE``, conditional status writes) keeps a duplicate safe, and
    refusing to run at all would be worse.
    """
    key = _key(f"idem:{idempotency_key}", rabbit_hole_id)
    try:
        acquired = bool(_get_redis().set(key, _now_iso(), ex=RUN_STATE_TTL_SECONDS, nx=True))
    except redis.RedisError as exc:
        log.error(
            "pipeline.idempotency_unavailable",
            rabbit_hole_id=rabbit_hole_id,
            error=str(exc),
            action="proceeding; stage idempotency covers the duplicate",
        )
        return True
    if not acquired:
        log.warning(
            "pipeline.duplicate_run_suppressed",
            rabbit_hole_id=rabbit_hole_id,
            idempotency_key=idempotency_key,
            action="this run request was already accepted",
        )
    return acquired


def _start_run(rabbit_hole_id: str, job_task_id: str | None) -> str:
    """
    Mint and arm a run epoch (P3, P10, P18).

    One ``MULTI`` so the epoch, the per-run chord flag, the job id and the
    cleared budget counters land together - a crash between them used to leave a
    hole with a live ``cost_usd`` key and no run to attribute it to.
    """
    run_id = str(uuid.uuid4())
    try:
        client = _get_redis()
        pipe = client.pipeline(transaction=True)
        pipe.delete(_key("crawl_dispatched", rabbit_hole_id))
        pipe.delete(_key("cost_usd", rabbit_hole_id))
        pipe.delete(_key("activity", rabbit_hole_id))
        pipe.delete(_key("finaliser_lock", rabbit_hole_id))
        pipe.set(run_id_key(rabbit_hole_id), run_id, ex=RUN_STATE_TTL_SECONDS)
        pipe.set(_key("chord_managed", rabbit_hole_id), run_id, ex=RUN_STATE_TTL_SECONDS)
        if job_task_id:
            pipe.set(_key("job_task_id", rabbit_hole_id), job_task_id, ex=RUN_STATE_TTL_SECONDS)
        pipe.execute()
    except redis.RedisError as exc:
        log.error("pipeline.run_state_arm_failed", rabbit_hole_id=rabbit_hole_id, error=str(exc))
    log.info("pipeline.run_started", rabbit_hole_id=rabbit_hole_id, run_id=run_id)
    return run_id


def _clear_run_state(rabbit_hole_id: str) -> None:
    """
    Drop everything this module keeps in Redis for the hole.

    P18: the budget counters are deleted here too. They carry a TTL, but a hole
    that has finished should not leave counters behind for the next run to
    inherit - and a counter written by a crash-interrupted ``INCR`` without its
    ``EXPIRE`` would otherwise be immortal.
    """
    try:
        client = _get_redis()
        for kind in (
            "chord_managed",
            "job_task_id",
            "activity",
            "finaliser_lock",
            "crawl_dispatched",
            "cost_usd",
        ):
            client.delete(_key(kind, rabbit_hole_id))
        # The run epoch is deliberately *not* deleted: it is what lets a late
        # finaliser recognise that this run already ran its tail, and it keeps
        # ``set_rabbit_hole_status`` refusing writes from superseded runs. It
        # expires with RUN_STATE_TTL_SECONDS.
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
    """
    A crawl finished (and, on the legacy path, already dispatched its extractions).

    The finaliser is armed **unconditionally** (P8): the chord unlock is a single
    Redis key, and a flush mid-run kills it with nothing to arm a fallback. Arming
    here means a lost unlock still ends in a contradiction → timeline → complete
    tail, deduplicated per run.
    """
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

    In a chord run this reports progress and re-arms the (deduplicated) fallback
    finaliser; in a legacy run it is the only thing that closes the hole.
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
    _arm_quiet_finaliser(rabbit_hole_id)


def arm_quiet_finaliser(rabbit_hole_id: str) -> None:
    """
    Public hook: arm the fallback finaliser for a run dispatched elsewhere (P10).

    ``expansion.expand_entity_task`` adds crawls to a hole that may already be
    running. That run's ``chord_managed`` flag is per-run, so an expansion is not
    "the run" - without this its claims would never get their contradiction and
    timeline pass.
    """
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
    _dispatch(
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
    run_id: str | None = None,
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
            run_id=run_id,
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
        run_id=run_id,
        max_cost_usd=MAX_COST_PER_RABBIT_HOLE,
        crawl_budget=crawl_budget(depth),
    )
    # A fresh dispatch may re-open a previously failed hole; a completed one stays
    # completed unless the operator forces it (P3).
    set_rabbit_hole_status(rabbit_hole_id, "running", run_id=run_id, reopen=True)
    _touch_activity(rabbit_hole_id)
    _progress(rabbit_hole_id, "expansion", "running")

    try:
        expansion = expand_topic(topic, selected)
    except PipelineError as exc:
        mark_hole_failed(
            rabbit_hole_id, str(exc), job_task_id=job_task_id, stage="expansion", run_id=run_id
        )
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
            run_id=run_id,
        )
        return

    failed_errback = _errback(
        rabbit_hole_id, "crawl task failed", "crawl", run_id=run_id, queue="crawl"
    )

    crawl_signatures = []
    for angle in expansion.angles:
        if not reserve_crawl_slot(rabbit_hole_id, depth):
            break
        crawl_signatures.append(
            _signature(
                CRAWL_TASK_BY_SOURCE_TYPE[angle.source_type],
                kwargs={
                    "rabbit_hole_id": rabbit_hole_id,
                    "query": angle.query,
                    "depth": depth,
                    "defer_extraction": True,
                },
                queue="crawl",
                link_error=failed_errback,
            )
        )

    if not crawl_signatures:
        mark_hole_failed(
            rabbit_hole_id,
            "no crawl task could be enqueued (crawl budget or cost ceiling reached)",
            job_task_id=job_task_id,
            stage="crawl",
            run_id=run_id,
        )
        return

    _progress(
        rabbit_hole_id,
        "crawl",
        "running",
        crawl_tasks=len(crawl_signatures),
        budget=crawl_budget(depth),
    )
    # P2: the chord *body* carries the errback, so a body failure is terminal.
    callback = _signature(
        EXTRACTION_FANOUT_TASK_NAME,
        kwargs={
            "rabbit_hole_id": rabbit_hole_id,
            "topic": topic,
            "depth": depth,
            "job_task_id": job_task_id,
            "run_id": run_id,
        },
        queue="crawl",
        link_error=_errback(
            rabbit_hole_id, "extraction fan-out failed", "extraction", run_id=run_id, queue="crawl"
        ),
    )
    chord(group(crawl_signatures))(callback)
    log.info(
        "pipeline.crawls_dispatched",
        rabbit_hole_id=rabbit_hole_id,
        crawl_tasks=len(crawl_signatures),
        budget=crawl_budget(depth),
        run_id=run_id,
        elapsed_ms=int((time.monotonic() - started) * 1000),
    )


def _claim_tail(rabbit_hole_id: str, run_id: str | None) -> bool:
    """
    Claim the right to run the tail once per run (P8, P10).

    The chord body and the quiet finaliser can both reach this point (the
    finaliser is armed unconditionally so a lost unlock is recoverable). ``SET
    NX`` keeps it to exactly one contradiction → timeline → complete per run.
    """
    key = _key(f"tail_fired:{run_id or 'legacy'}", rabbit_hole_id)
    try:
        return bool(_get_redis().set(key, _now_iso(), ex=RUN_STATE_TTL_SECONDS, nx=True))
    except redis.RedisError as exc:
        log.error(
            "pipeline.tail_claim_unavailable",
            rabbit_hole_id=rabbit_hole_id,
            error=str(exc),
            action="running the tail; both stages are idempotent",
        )
        return True


def _dispatch_tail(
    rabbit_hole_id: str,
    *,
    job_task_id: str | None,
    run_id: str | None = None,
    **stats: Any,
) -> None:
    """
    contradiction → timeline → mark_hole_complete, with an errback on every link.

    Every signature is *immutable*: inside a chain Celery passes the previous
    result positionally, and ``contradiction_task(rabbit_hole_id)`` /
    ``timeline_task(rabbit_hole_id)`` already bind ``rabbit_hole_id`` as their
    first argument - without ``immutable`` that is an immediate
    ``TypeError: got multiple values for argument 'rabbit_hole_id'``. Their real
    input is the hole id in kwargs, not the previous stage's return value.

    Contradiction and timeline are idempotent (atomic pair claims, ``MERGE``d
    events), so re-running the tail after a partial failure is safe.
    """
    if not _claim_tail(rabbit_hole_id, run_id):
        log.info(
            "pipeline.tail_already_fired",
            rabbit_hole_id=rabbit_hole_id,
            run_id=run_id,
            action="the chord body or the fallback finaliser already ran this tail",
        )
        return

    failed_errback = _errback(
        rabbit_hole_id, "tail stage failed", "contradiction", run_id=run_id, queue="contradiction"
    )

    contradiction_sig = _signature(
        CONTRADICTION_TASK_NAME,
        kwargs={"rabbit_hole_id": rabbit_hole_id},
        queue="contradiction",
        immutable=True,
        link_error=failed_errback,
    )
    timeline_sig = _signature(
        TIMELINE_TASK_NAME,
        kwargs={"rabbit_hole_id": rabbit_hole_id},
        queue="extraction",
        immutable=True,
        link_error=failed_errback,
    )
    # P2: the completion mark itself gets an errback - if it cannot write, the
    # hole must fail rather than sit at "running" with every stage done.
    complete_sig = _signature(
        MARK_COMPLETE_TASK_NAME,
        kwargs={
            "rabbit_hole_id": rabbit_hole_id,
            "job_task_id": job_task_id,
            "stats": dict(stats),
            "run_id": run_id,
        },
        queue="crawl",
        immutable=True,
        link_error=_errback(
            rabbit_hole_id,
            "completion mark failed",
            "completion",
            run_id=run_id,
            queue="crawl",
        ),
    )

    chain(contradiction_sig, timeline_sig, complete_sig).apply_async()
    log.info(
        "pipeline.tail_dispatched",
        rabbit_hole_id=rabbit_hole_id,
        job_task_id=job_task_id,
        run_id=run_id,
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
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """
    Orchestrator entry point. Idempotent on retry: a second run re-expands and
    re-crawls into the same deterministic source/claim ids.

    P17: ``idempotency_key`` (client-supplied, or derived from
    user+topic+time bucket) collapses duplicate dispatches onto one run, and the
    job row is written *before* anything is enqueued so the sweeper always has a
    row to reconcile against.

    P1: the errback is attached at dispatch (:func:`dispatch_run_pipeline`), the
    ``task_failure`` signal covers the cases where it cannot run, and the sweep's
    reconciliation covers a hard kill that emits nothing at all.
    """
    task_id = getattr(self.request, "id", None)
    heartbeat(task_id)
    run_id: str | None = None
    key = idempotency_key or derive_idempotency_key(rabbit_hole_id, topic)
    try:
        if not _acquire_idempotency(rabbit_hole_id, key):
            return {
                "rabbit_hole_id": rabbit_hole_id,
                "status": "duplicate_suppressed",
                "idempotency_key": key,
            }
        # Row first, task second (P17).
        upsert_job_row(
            celery_task_id=str(task_id),
            rabbit_hole_id=rabbit_hole_id,
            job_type="pipeline",
            status="running",
        )
        run_id = _start_run(rabbit_hole_id, str(task_id) if task_id else None)
        run_pipeline(
            rabbit_hole_id,
            topic,
            depth,
            list(source_types or ["article"]),
            job_task_id=str(task_id) if task_id else None,
            run_id=run_id,
        )
    except SoftTimeLimitExceeded as exc:
        mark_hole_failed(
            rabbit_hole_id,
            f"orchestrator soft time limit: {exc}",
            job_task_id=str(task_id) if task_id else None,
            run_id=run_id,
        )
        raise
    except Exception as exc:
        mark_hole_failed(
            rabbit_hole_id,
            f"orchestrator crashed: {exc}",
            job_task_id=str(task_id) if task_id else None,
            run_id=run_id,
        )
        raise
    return {
        "rabbit_hole_id": rabbit_hole_id,
        "status": "dispatched",
        "run_id": run_id,
        "idempotency_key": key,
    }


def dispatch_run_pipeline(
    rabbit_hole_id: str,
    topic: str,
    *,
    depth: int = 2,
    source_types: list[str] | None = None,
    idempotency_key: str | None = None,
    queue: str = "crawl",
) -> str | None:
    """
    Dispatch the orchestrator with its errback attached (P1).

    ``link_error`` cannot be attached by the task itself — Celery only honours it
    on ``apply_async``/``send_task`` — so the dispatcher has to do it. This is the
    dispatcher the API should use instead of a bare ``send_task`` by name; until
    it does, ``celery_app.on_task_failure`` closes the hole for a soft failure and
    ``sweep_stuck_jobs`` closes it for a hard kill.
    """
    errback = _errback(
        rabbit_hole_id,
        "orchestrator failed",
        "pipeline",
        run_id=_current_run_id(rabbit_hole_id),
        queue=queue,
    )
    return _dispatch(
        RUN_PIPELINE_TASK_NAME,
        kwargs={
            "rabbit_hole_id": rabbit_hole_id,
            "topic": topic,
            "depth": depth,
            "source_types": list(source_types or ["article"]),
            "idempotency_key": idempotency_key or derive_idempotency_key(rabbit_hole_id, topic),
        },
        queue=queue,
        link_error=errback,
    )


@app.task(bind=True, name=EXTRACTION_FANOUT_TASK_NAME, ignore_result=True)
def extraction_fanout_task(
    self,
    crawl_results: list[dict[str, Any]] | None,
    *,
    rabbit_hole_id: str,
    topic: str = "",
    depth: int = 2,
    job_task_id: str | None = None,
    run_id: str | None = None,
) -> None:
    """
    Chord callback after every crawl succeeded: fan extraction out as a chord.

    Runs exactly once per hole. If no crawl produced a source the hole is closed
    here (contradiction on zero claims is a wasted LLM pass, but completion still
    has to happen).
    """
    heartbeat(getattr(self.request, "id", None))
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
        run_id=run_id,
    )
    _progress(rabbit_hole_id, "crawl", "completed", sources=len(payloads))

    if not payloads:
        log.warning("pipeline.no_sources", rabbit_hole_id=rabbit_hole_id, topic=topic)
        _dispatch_tail(
            rabbit_hole_id,
            job_task_id=job_task_id,
            run_id=run_id,
            sources=0,
        )
        return

    failed_errback = _errback(
        rabbit_hole_id, "extraction task failed", "extraction", run_id=run_id, queue="extraction"
    )

    extraction_signatures = [
        _signature(
            EXTRACTION_TASK_NAME,
            kwargs=dict(payload),
            queue="extraction",
            link_error=failed_errback,
        )
        for payload in payloads
    ]
    _progress(rabbit_hole_id, "extraction", "running", sources=len(extraction_signatures))
    # P2 + P6: the body carries its errback and the expected header size, so it
    # can tell a short/expired header from a genuinely empty one.
    chord(group(extraction_signatures))(
        _signature(
            FINALIZE_HOLE_TASK_NAME,
            kwargs={
                "rabbit_hole_id": rabbit_hole_id,
                "topic": topic,
                "depth": depth,
                "job_task_id": job_task_id,
                "run_id": run_id,
                "expected_sources": len(extraction_signatures),
            },
            queue="crawl",
            link_error=_errback(
                rabbit_hole_id,
                "extraction finaliser failed",
                "extraction",
                run_id=run_id,
                queue="crawl",
            ),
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
    run_id: str | None = None,
    expected_sources: int | None = None,
) -> None:
    """
    Chord callback after every extraction succeeded: run the tail once.

    P6: a chord header whose results partly expired fires its body with missing
    entries. The old body summed whatever it received, reported ``sources=0,
    claims=0`` and marked the hole COMPLETED with data silently missing. The
    expected header size is now carried in the body's own kwargs, and a short or
    empty result set fails the hole instead.
    """
    heartbeat(getattr(self.request, "id", None))
    results = list(extraction_results or [])
    received = len(results)
    missing = [i for i, item in enumerate(results) if not isinstance(item, dict)]
    expected = expected_sources if isinstance(expected_sources, int) else None

    claims = 0
    for result in results:
        if isinstance(result, dict) and isinstance(result.get("claims"), int):
            claims += int(result["claims"])

    incomplete = bool(missing) or (expected is not None and received < expected)
    log.info(
        "pipeline.extractions_complete",
        rabbit_hole_id=rabbit_hole_id,
        sources=received,
        expected_sources=expected,
        missing_entries=len(missing),
        claims=claims,
        topic=topic,
        depth=depth,
        run_id=run_id,
    )
    _progress(
        rabbit_hole_id,
        "extraction",
        "completed" if not incomplete else "incomplete",
        sources=received,
        expected_sources=expected,
        claims=claims,
    )

    if incomplete:
        mark_hole_failed(
            rabbit_hole_id,
            f"extraction header incomplete: received {received} of "
            f"{expected if expected is not None else '?'} results "
            f"({len(missing)} unreadable entries) - a header result expired or was "
            f"lost, so the graph would be silently partial",
            job_task_id=job_task_id,
            stage="extraction",
            run_id=run_id,
        )
        return

    _dispatch_tail(
        rabbit_hole_id,
        job_task_id=job_task_id,
        run_id=run_id,
        sources=received,
        claims=claims,
    )


@app.task(bind=True, name=FINALIZE_WHEN_QUIET_TASK_NAME, ignore_result=True)
def finalize_when_quiet_task(self, rabbit_hole_id: str, deferrals: int = 0) -> None:
    """
    Legacy-run finaliser: wait for a quiet period, then run the tail once.

    Bounded: after ``MAX_QUIET_DEFERRALS`` deferrals it fires anyway and says so,
    so a hole that keeps trickling can never postpone completion indefinitely.

    P9: the job task id is read *before* ``_clear_run_state`` deletes it. Reading
    it afterwards always produced ``None``, so the job row was never completed -
    one of the two reasons a hole could sit ``running`` with all its work done.
    """
    last = _last_activity(rabbit_hole_id)
    quiet_for = (time.time() - last) if last is not None else None

    if (
        quiet_for is not None
        and quiet_for < QUIET_PERIOD_SECONDS
        and deferrals < MAX_QUIET_DEFERRALS
    ):
        _dispatch(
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

    # Read the state we are about to delete, in the right order (P9).
    job_task_id = _run_job_task_id(rabbit_hole_id)
    run_id = _current_run_id(rabbit_hole_id)
    log.warning(
        "pipeline.finaliser_fired",
        rabbit_hole_id=rabbit_hole_id,
        quiet_for_seconds=None if quiet_for is None else round(quiet_for, 1),
        deferrals=deferrals,
        job_task_id=job_task_id,
        run_id=run_id,
        reason="quiet period reached or deferral cap hit",
    )
    _dispatch_tail(rabbit_hole_id, job_task_id=job_task_id, run_id=run_id)
    _clear_run_state(rabbit_hole_id)


@app.task(name=MARK_COMPLETE_TASK_NAME, ignore_result=True)
def mark_hole_complete_task(
    rabbit_hole_id: str,
    job_task_id: str | None = None,
    stats: dict[str, Any] | None = None,
    run_id: str | None = None,
) -> None:
    """Terminal success. Safe to call twice (the status write is conditional)."""
    mark_hole_complete(rabbit_hole_id, job_task_id=job_task_id, stats=stats, run_id=run_id)


@app.task(name=MARK_FAILED_TASK_NAME, ignore_result=True)
def mark_hole_failed_task(
    request: Any = None,
    exc: BaseException | None = None,
    traceback: str | None = None,
    *,
    rabbit_hole_id: str | None = None,
    reason: str = "pipeline stage failed",
    stage: str = "pipeline",
    run_id: str | None = None,
) -> None:
    """
    ``link_error`` handler for every signature this module dispatches.

    Celery calls an errback with ``(request, exc, traceback)`` when its arity is
    greater than one, so the failed task's ``request`` is available here and the
    hole id can be recovered from its kwargs — which is what lets the
    orchestrator's errback be attached at dispatch time without knowing the hole
    at decoration time. Older call shapes (``(task_id,)``) are tolerated.
    """
    hole_id = rabbit_hole_id
    if hole_id is None and not isinstance(request, str | bytes | None):
        kwargs = getattr(request, "kwargs", None) or {}
        value = kwargs.get("rabbit_hole_id") if isinstance(kwargs, dict) else None
        hole_id = str(value) if value else None
    if not hole_id:
        log.error(
            "pipeline.errback_without_hole",
            reason=reason,
            request=repr(request)[:300],
            error=repr(exc)[:300],
        )
        return
    detail = f"{reason}: {exc}" if exc is not None else reason
    mark_hole_failed(
        hole_id,
        detail,
        job_task_id=_run_job_task_id(hole_id),
        stage=stage,
        run_id=run_id or _current_run_id(hole_id),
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
