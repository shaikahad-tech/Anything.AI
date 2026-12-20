"""
Topic Expansion Task.

1. Calls the provider-agnostic chat client with the QUERY_EXPANSION_V1 prompt.
2. Validates the plan, fans out one crawl task per (search_angle, source_type).
3. Joins the fan-out with a **chord**, so something actually fires when the last
   crawl finishes.
4. Publishes job_progress / job_failed events to Redis pub/sub.

Fixes over the original, in order of how badly they hurt:

* **``angle["query"]`` no longer raises ``KeyError``.** The LLM is asked for a
  ``query`` field but is free to omit it, return ``null``, return a non-string,
  or return a 2 kB paragraph. Every angle is validated (non-empty ``str``,
  length-capped) and invalid angles are skipped and counted instead of killing
  the whole expansion - which used to fail *after* the LLM call, burning tokens
  and dispatching nothing.
* **The plan is parsed defensively.** A bare ``split("```json")`` breaks on
  `` ```JSON ``, on prose before the fence, and on trailing commentary. The
  parser now unwraps fences case-insensitively, falls back to the first balanced
  ``{...}`` object, and raises a typed ``LLMError`` (retried) instead of letting
  ``json.JSONDecodeError`` escape into an opaque Celery traceback.
* **``depth`` is honoured.** It used to be forwarded to crawlers and otherwise
  ignored, so a depth-1 request and a depth-3 request fetched exactly the same
  amount. Depth now caps how many angles are dispatched (4 / 8 / 12) and is
  clamped to the API's 1-3 contract before being forwarded.
* **Completion is signalled by a chord, not by hope.** ``group(...).apply_async()``
  fired the crawls and returned immediately, so the job was reported "completed"
  while every crawl was still running and nothing ever closed the loop. The group
  now feeds an ``expansion_finalize_task`` callback that aggregates the crawl
  results and emits the terminal event, with an error callback for the failure
  path.
* **``source_type`` comes from the ``SourceType`` enum.** The LLM's string was
  used raw: unknown values were silently skipped, and known-but-unrequested ones
  were filtered by a truthiness check that also disabled filtering when the
  request list was empty. It is now parsed through the enum, unknown values are
  logged and dropped, and an empty request list means "the article default".
* **Duplicate angles are collapsed** on ``(query, source_type)`` so a chatty
  model cannot dispatch the same crawl five times against a rate-limited crawler.
* **Every WebSocket event carries a real UTC timestamp** (``""`` before), and the
  error path publishes ``job_failed`` before retrying.
* **P10 — an expansion arms its own finaliser.** ``chord_managed`` is per run, and
  an entity expansion on a live hole is not "the run": its crawls would land, its
  extractions would run, and nothing would ever schedule the contradiction and
  timeline pass over the claims they produced. Both expansion paths now arm the
  fallback finaliser themselves.

Task names and signatures are unchanged: ``expand_topic_task`` and
``expand_entity_task`` are dispatched by name from ``api/app/celery_client.py``.
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any, Final

import httpx
import structlog
from celery import chord, group
from celery.canvas import Signature
from celery.exceptions import SoftTimeLimitExceeded
from neo4j import Driver, GraphDatabase
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from rhm_llm_client import LLMError, SyncChatClient, fast_model
from rhm_llm_prompts import QUERY_EXPANSION_V1
from rhm_shared_types.models import NodeLabel, SourceType
from workers.celery_app import app
from workers.pipeline import arm_quiet_finaliser
from workers.utils.pubsub import publish_ws, ws_event

log = structlog.get_logger(__name__)

NEO4J_URI: Final = os.environ.get("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER: Final = os.environ.get("NEO4J_USER", "neo4j")
NEO4J_PASSWORD: Final = os.environ.get("NEO4J_PASSWORD", "rabbitholepass")

# Depth is the API's 1-3 breadth knob; it now actually bounds the fan-out.
MAX_ANGLES_BY_DEPTH: Final[dict[int, int]] = {1: 4, 2: 8, 3: 12}
DEFAULT_MAX_ANGLES: Final = 8
MIN_DEPTH: Final = 1
MAX_DEPTH: Final = 3
MAX_QUERY_CHARS: Final = 300
MAX_RATIONALE_CHARS: Final = 200

SOURCE_TYPE_TASKS: Final[dict[SourceType, str]] = {
    SourceType.ARTICLE: "workers.tasks.crawl_article.crawl_article_task",
    SourceType.REDDIT: "workers.tasks.crawl_reddit.crawl_reddit_task",
    SourceType.YOUTUBE: "workers.tasks.crawl_youtube.crawl_youtube_task",
    SourceType.PAPER: "workers.tasks.crawl_papers.crawl_papers_task",
}


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


@app.task(
    bind=True,
    name="workers.tasks.expansion.expand_topic_task",
    max_retries=3,
    default_retry_delay=10,
)
def expand_topic_task(
    self,
    rabbit_hole_id: str,
    topic: str,
    depth: int,
    source_types: list[str],
) -> dict[str, Any]:
    """Expand a topic into search angles and dispatch crawl jobs."""
    try:
        rabbit_hole_id = _require_uuid(rabbit_hole_id, "rabbit_hole_id")
        topic = _require_text(topic, "topic")
        breadth = _clamp_depth(depth)
        wanted = _normalise_source_types(source_types)

        log.info(
            "expansion.start",
            rabbit_hole_id=rabbit_hole_id,
            topic=topic,
            depth=breadth,
            source_types=sorted(st.value for st in wanted),
        )
        publish_ws(
            rabbit_hole_id,
            ws_event("job_progress", rabbit_hole_id, {"stage": "expansion", "status": "running"}),
        )

        plan = _request_plan(topic)
        limit = MAX_ANGLES_BY_DEPTH.get(breadth, DEFAULT_MAX_ANGLES)
        angles, rejected = _validated_angles(plan, wanted, limit)

        dispatched = _dispatch_crawls(rabbit_hole_id, angles, breadth)

        if dispatched:
            # Chord, not a bare group: the callback only runs once every crawl
            # has finished, and it is what tells the UI the stage is over.
            chord(
                group(dispatched),
                expansion_finalize_task.s(
                    rabbit_hole_id=rabbit_hole_id,
                    stage="expansion",
                    dispatched=len(dispatched),
                ),
            ).apply_async(
                link_error=expansion_failed_task.s(
                    rabbit_hole_id=rabbit_hole_id,
                    stage="expansion",
                )
            )
            # P10: the chord callback is a progress event, not the pipeline tail.
            # Arm the finaliser so this fan-out's claims still get their
            # contradiction + timeline pass even if the chord unlock is lost.
            arm_quiet_finaliser(rabbit_hole_id)
        else:
            log.warning(
                "expansion.nothing_dispatched",
                rabbit_hole_id=rabbit_hole_id,
                rejected_angles=rejected,
            )
            publish_ws(
                rabbit_hole_id,
                ws_event(
                    "job_progress",
                    rabbit_hole_id,
                    {
                        "stage": "expansion",
                        "status": "completed",
                        "search_angles": 0,
                        "crawl_jobs_dispatched": 0,
                        "rejected_angles": rejected,
                    },
                ),
            )

        result = {
            "rabbit_hole_id": rabbit_hole_id,
            "search_angles": len(angles),
            "jobs_dispatched": len(dispatched),
            "rejected_angles": rejected,
            "depth": breadth,
        }
        log.info("expansion.dispatched", **result)
        return result

    except SoftTimeLimitExceeded as exc:
        # P11: never retry an already-timed-out task.
        log.error(
            "expansion.soft_time_limit",
            rabbit_hole_id=rabbit_hole_id,
            error=str(exc),
            action="terminal failure, not retried",
        )
        raise
    except ValueError as exc:
        # Bad input cannot be fixed by retrying.
        log.error("expansion.invalid_input", rabbit_hole_id=rabbit_hole_id, error=str(exc))
        raise
    except Exception as exc:
        log.error(
            "expansion.failed",
            rabbit_hole_id=rabbit_hole_id,
            topic=topic,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        publish_ws(
            rabbit_hole_id,
            ws_event(
                "job_failed",
                rabbit_hole_id,
                {"stage": "expansion", "error": str(exc)},
            ),
        )
        raise self.retry(exc=exc)


@app.task(
    bind=True,
    name="workers.tasks.expansion.expand_entity_task",
    max_retries=3,
    default_retry_delay=10,
)
def expand_entity_task(
    self,
    rabbit_hole_id: str,
    node_id: str,
    depth: int,
) -> dict[str, Any]:
    """Expand a specific entity node into additional crawl jobs.

    The original searched for the node's *UUID*, which can never match anything.
    The entity's display name is now resolved from Neo4j (labels taken from
    ``NodeLabel``) and used as the query.
    """
    try:
        rabbit_hole_id = _require_uuid(rabbit_hole_id, "rabbit_hole_id")
        node_id = _require_text(node_id, "node_id")
        breadth = _clamp_depth(depth)

        entity_text = _resolve_entity_text(rabbit_hole_id, node_id)
        if not entity_text:
            log.warning(
                "expansion.entity_not_found",
                rabbit_hole_id=rabbit_hole_id,
                node_id=node_id,
            )
            publish_ws(
                rabbit_hole_id,
                ws_event(
                    "job_failed",
                    rabbit_hole_id,
                    {
                        "stage": "entity_expansion",
                        "error": "entity node not found",
                        "node_id": node_id,
                    },
                ),
            )
            return {
                "rabbit_hole_id": rabbit_hole_id,
                "node_id": node_id,
                "jobs_dispatched": 0,
                "error": "entity_not_found",
            }

        publish_ws(
            rabbit_hole_id,
            ws_event(
                "job_progress",
                rabbit_hole_id,
                {"stage": "entity_expansion", "status": "running", "entity": entity_text},
            ),
        )

        angles = [
            {"query": entity_text, "source_type": SourceType.ARTICLE.value},
            {"query": entity_text, "source_type": SourceType.REDDIT.value},
        ]
        dispatched = _dispatch_crawls(rabbit_hole_id, angles, breadth)

        if dispatched:
            chord(
                group(dispatched),
                expansion_finalize_task.s(
                    rabbit_hole_id=rabbit_hole_id,
                    stage="entity_expansion",
                    dispatched=len(dispatched),
                ),
            ).apply_async(
                link_error=expansion_failed_task.s(
                    rabbit_hole_id=rabbit_hole_id,
                    stage="entity_expansion",
                )
            )
            # P10: an entity expansion on a live hole never armed a finaliser, so
            # the claims it produced were never given a contradiction/timeline
            # pass. Arm one for this fan-out explicitly.
            arm_quiet_finaliser(rabbit_hole_id)

        log.info(
            "expansion.entity_dispatched",
            rabbit_hole_id=rabbit_hole_id,
            node_id=node_id,
            entity=entity_text,
            jobs=len(dispatched),
        )
        return {
            "rabbit_hole_id": rabbit_hole_id,
            "node_id": node_id,
            "entity": entity_text,
            "jobs_dispatched": len(dispatched),
        }

    except SoftTimeLimitExceeded as exc:
        log.error(
            "expansion.entity_soft_time_limit",
            rabbit_hole_id=rabbit_hole_id,
            node_id=node_id,
            error=str(exc),
            action="terminal failure, not retried",
        )
        raise
    except ValueError as exc:
        log.error(
            "expansion.entity_invalid_input",
            rabbit_hole_id=rabbit_hole_id,
            node_id=node_id,
            error=str(exc),
        )
        raise
    except Exception as exc:
        log.error(
            "expansion.entity_failed",
            rabbit_hole_id=rabbit_hole_id,
            node_id=node_id,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        publish_ws(
            rabbit_hole_id,
            ws_event(
                "job_failed",
                rabbit_hole_id,
                {"stage": "entity_expansion", "error": str(exc), "node_id": node_id},
            ),
        )
        raise self.retry(exc=exc)


@app.task(
    bind=True,
    name="workers.tasks.expansion.expansion_finalize_task",
    max_retries=0,
)
def expansion_finalize_task(
    self,
    results: list[Any] | None = None,
    *,
    rabbit_hole_id: str = "",
    stage: str = "expansion",
    dispatched: int = 0,
) -> dict[str, Any]:
    """Chord callback: runs once every crawl in the fan-out has settled."""
    results = results or []
    sources_created = 0
    failed = 0
    for item in results:
        if isinstance(item, dict):
            try:
                sources_created += int(item.get("sources_created") or 0)
            except (TypeError, ValueError):
                log.warning("expansion.finalize_bad_count", item=str(item)[:200])
            if item.get("error"):
                failed += 1
        elif item is None:
            failed += 1

    payload = {
        "stage": stage,
        "status": "completed",
        "crawl_jobs_dispatched": dispatched,
        "crawl_jobs_finished": len(results),
        "crawl_jobs_failed": failed,
        "sources_created": sources_created,
    }
    publish_ws(rabbit_hole_id, ws_event("job_progress", rabbit_hole_id, payload))
    log.info("expansion.completed", rabbit_hole_id=rabbit_hole_id, **payload)
    return {"rabbit_hole_id": rabbit_hole_id, **payload}


@app.task(
    bind=True,
    name="workers.tasks.expansion.expansion_failed_task",
    max_retries=0,
)
def expansion_failed_task(
    self,
    request: Any = None,
    exc: BaseException | None = None,
    traceback: str | None = None,
    *,
    rabbit_hole_id: str = "",
    stage: str = "expansion",
) -> dict[str, Any]:
    """Chord error callback: a crawl in the fan-out raised."""
    message = str(exc) if exc is not None else "crawl failed"
    log.error(
        "expansion.crawl_failed",
        rabbit_hole_id=rabbit_hole_id,
        stage=stage,
        error=message,
        error_type=type(exc).__name__ if exc is not None else None,
        traceback=traceback,
    )
    publish_ws(
        rabbit_hole_id,
        ws_event("job_failed", rabbit_hole_id, {"stage": stage, "error": message}),
    )
    return {"rabbit_hole_id": rabbit_hole_id, "stage": stage, "error": message}


# ---------------------------------------------------------------------------
# Plan building / validation
# ---------------------------------------------------------------------------


@retry(
    retry=retry_if_exception_type((LLMError, httpx.HTTPError)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=20),
    reraise=True,
)
def _request_plan(topic: str) -> dict[str, Any]:
    """Ask the model for a search plan and return it as a parsed mapping."""
    prompt = QUERY_EXPANSION_V1.format(topic=topic)
    completion = SyncChatClient().complete(
        system="You are a research strategist. Return only valid JSON.",
        messages=[{"role": "user", "content": prompt}],
        model=fast_model(),
        max_tokens=2048,
        temperature=0.2,
    )
    log.info(
        "expansion.llm",
        topic=topic,
        model=fast_model(),
        input_tokens=completion.input_tokens,
        output_tokens=completion.output_tokens,
        cost_usd=completion.cost_usd,
    )
    return _parse_json_object(completion.text, context=topic)


def _parse_json_object(text: str, *, context: str) -> dict[str, Any]:
    """Extract a JSON object from model output, tolerating fences and prose."""
    cleaned = (text or "").strip()
    if not cleaned:
        raise LLMError(f"empty LLM response for {context!r}")

    # Unwrap a fenced block, whatever the fence's case and language tag.
    if "```" in cleaned:
        parts = cleaned.split("```")
        # parts[0] = prose before, parts[1] = fence body, parts[2] = prose after
        if len(parts) >= 2 and parts[1].strip():
            body = parts[1].strip()
            if body[:4].lower() == "json":
                body = body[4:].strip()
            cleaned = body

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end <= start:
            raise LLMError(
                f"no JSON object in LLM response for {context!r}: {cleaned[:200]!r}"
            ) from None
        try:
            parsed = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError as exc:
            raise LLMError(
                f"unparseable LLM JSON for {context!r} ({exc}): {cleaned[:200]!r}"
            ) from exc

    if not isinstance(parsed, dict):
        raise LLMError(
            f"LLM response for {context!r} was {type(parsed).__name__}, expected an object"
        )
    return parsed


def _validated_angles(
    plan: dict[str, Any],
    wanted: set[SourceType],
    limit: int,
) -> tuple[list[dict[str, str]], int]:
    """Normalise the model's angles; returns (accepted, rejected_count)."""
    raw_angles = plan.get("search_angles")
    if not isinstance(raw_angles, list):
        log.warning("expansion.no_search_angles", plan_keys=sorted(plan)[:10])
        return [], 0

    accepted: list[dict[str, str]] = []
    rejected = 0
    seen: set[tuple[str, str]] = set()

    for index, raw in enumerate(raw_angles):
        if not isinstance(raw, dict):
            rejected += 1
            log.warning("expansion.angle_not_object", index=index, got=type(raw).__name__)
            continue

        query = raw.get("query")
        if not isinstance(query, str) or not query.strip():
            rejected += 1
            log.warning("expansion.angle_missing_query", index=index, keys=sorted(raw))
            continue
        query = " ".join(query.split())[:MAX_QUERY_CHARS]

        raw_type = raw.get("source_type")
        source_type = _parse_source_type(raw_type)
        if source_type is None:
            rejected += 1
            log.warning("expansion.angle_invalid_source_type", index=index, source_type=raw_type)
            continue
        if source_type not in wanted:
            rejected += 1
            log.debug(
                "expansion.angle_unrequested_source_type",
                index=index,
                source_type=source_type.value,
            )
            continue

        key = (query.lower(), source_type.value)
        if key in seen:
            log.debug("expansion.angle_duplicate", query=query, source_type=source_type.value)
            continue
        seen.add(key)

        rationale = raw.get("rationale")
        accepted.append(
            {
                "query": query,
                "source_type": source_type.value,
                "rationale": str(rationale)[:MAX_RATIONALE_CHARS] if rationale else "",
            }
        )

    if len(accepted) > limit:
        log.info("expansion.angles_truncated", accepted=len(accepted), limit=limit)
        accepted = accepted[:limit]

    return accepted, rejected


def _dispatch_crawls(
    rabbit_hole_id: str,
    angles: list[dict[str, str]],
    depth: int,
) -> list[Signature]:
    """Build one Celery signature per validated angle."""
    signatures: list[Signature] = []
    for angle in angles:
        source_type = _parse_source_type(angle.get("source_type"))
        if source_type is None:  # already validated; defensive
            continue
        task_name = SOURCE_TYPE_TASKS.get(source_type)
        if task_name is None:  # pragma: no cover - mapping is exhaustive
            log.error("expansion.no_task_for_source_type", source_type=source_type.value)
            continue
        signatures.append(
            app.signature(
                task_name,
                kwargs={
                    "rabbit_hole_id": rabbit_hole_id,
                    "query": angle["query"],
                    "depth": depth,
                },
            )
        )
    return signatures


def _resolve_entity_text(rabbit_hole_id: str, node_id: str) -> str | None:
    """Look up an entity's display name; labels come from the NodeLabel enum."""
    driver: Driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASSWORD))
    try:
        with driver.session() as session:
            record = session.run(
                """
                MATCH (n)
                WHERE n.id = $node_id
                  AND n.rabbit_hole_id = $rabbit_hole_id
                  AND any(l IN labels(n) WHERE l IN $labels)
                RETURN coalesce(n.name, n.title, n.text, n.url) AS entity_text
                LIMIT 1
                """,
                {
                    "node_id": node_id,
                    "rabbit_hole_id": rabbit_hole_id,
                    "labels": [label.value for label in NodeLabel],
                },
            ).single()
    finally:
        driver.close()

    if record is None:
        return None
    text = record["entity_text"]
    if not isinstance(text, str) or not text.strip():
        return None
    return " ".join(text.split())[:MAX_QUERY_CHARS]


# ---------------------------------------------------------------------------
# Small validators
# ---------------------------------------------------------------------------


def _require_uuid(value: object, field: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a UUID, got {value!r}") from exc


def _require_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return " ".join(value.split())


def _clamp_depth(depth: object) -> int:
    try:
        parsed = int(depth)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        log.warning("expansion.depth_invalid", depth=depth, using=MIN_DEPTH)
        return MIN_DEPTH
    if parsed < MIN_DEPTH or parsed > MAX_DEPTH:
        clamped = max(MIN_DEPTH, min(MAX_DEPTH, parsed))
        log.warning("expansion.depth_clamped", requested=depth, using=clamped)
        return clamped
    return parsed


def _parse_source_type(value: object) -> SourceType | None:
    if isinstance(value, SourceType):
        return value
    if not isinstance(value, str):
        return None
    try:
        return SourceType(value.strip().lower())
    except ValueError:
        return None


def _normalise_source_types(values: object) -> set[SourceType]:
    """Parse the requested source types, defaulting to articles."""
    if isinstance(values, str):
        candidates: list[object] = [values]
    elif isinstance(values, list | tuple | set):
        candidates = list(values)
    else:
        candidates = []

    wanted: set[SourceType] = set()
    for candidate in candidates:
        parsed = _parse_source_type(candidate)
        if parsed is None:
            log.warning("expansion.unknown_requested_source_type", value=str(candidate)[:60])
            continue
        wanted.add(parsed)

    if not wanted:
        log.info("expansion.source_types_defaulted", using=SourceType.ARTICLE.value)
        wanted.add(SourceType.ARTICLE)
    return wanted
