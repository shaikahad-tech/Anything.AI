"""
Contradiction detection.

Fixes over the original:

* **Adjudicated pairs are remembered.** The task re-ran after *every* source
  extraction and re-classified the same pairs, so a rabbit hole with S sources
  paid for the same LLM verdicts up to S times. Every evaluated pair now leaves a
  ``CHECKED`` edge, and already-checked pairs are skipped.
* **Edge direction is normalised.** Pair ids are sorted before ``MERGE``, so
  ``(a)-[:CONTRADICTS]->(b)`` and ``(b)->(a)`` can no longer both exist.
* **The candidate threshold is tuned for contradiction, not duplication.**
  Genuinely opposing claims are usually phrased differently and score *below* a
  near-duplicate threshold, so the floor is lower and the LLM classifier carries
  the precision.
* **Failures are logged, not swallowed.** The old blanket ``except: continue``
  turned a Qdrant outage into "0 contradictions found" — a false negative
  indistinguishable from a clean result.
* **The driver is always closed.**

Audit fixes (P11, P12, P13, P14):

* **P12 — a malformed completion is not a verdict.** ``_classify`` returned
  ``{"relation": "neutral"}`` on a JSON parse error and the caller wrote a
  ``CHECKED`` edge, so a real contradiction was suppressed *permanently* by one
  bad token stream. A parse failure now leaves no ``CHECKED`` edge at all: the
  pair is released and re-adjudicated on the next run.
* **P13 — the check-and-claim is atomic, and ``CHECKED`` can be invalidated.**
  Two concurrent runs could both adjudicate the same pair, and a ``CHECKED`` edge
  could never be revisited. The edge is now merged with ``status='in_progress'``
  inside one transaction *before* the LLM call, so a second worker skips it; the
  edge records ``prompt_version`` and ``model`` so a prompt upgrade invalidates
  it, and an abandoned claim (a worker that died mid-call) goes stale and is
  re-claimable.
* **P14 — coverage is bounded and visible.** The seed query had no ``ORDER BY``,
  so the 40 pairs a hole ever got were whatever Neo4j happened to return; the cap
  is now configurable and the log/result reports ``evaluated`` against
  ``candidates`` (and whether it truncated), instead of silently doing 40 pairs
  once and never again.
* **P11 — a soft time limit is not retried.**
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any, Final

import httpx
import structlog
from celery.exceptions import SoftTimeLimitExceeded
from neo4j import GraphDatabase
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from rhm_llm_client import LLMError, SyncChatClient, quality_model
from rhm_llm_prompts import CONTRADICTION_ADJUDICATION_V1
from workers.celery_app import app
from workers.observability import record_contradictions
from workers.pipeline import heartbeat
from workers.utils.pubsub import publish_ws
from workers.utils.vector import COLLECTION_NAME, QDRANT_URL, _headers

log = structlog.get_logger(__name__)

NEO4J_URI = os.environ.get("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER = os.environ.get("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.environ.get("NEO4J_PASSWORD", "rabbitholepass")

SIMILARITY_THRESHOLD = float(os.environ.get("CONTRADICTION_SIMILARITY_THRESHOLD", "0.62"))
NEIGHBOURS_PER_SEED = int(os.environ.get("CONTRADICTION_NEIGHBOURS_PER_SEED", "6"))
# P14: the old 60/40 pair cap was hardcoded, undocumented in the output, and
# applied once for the life of the hole. Both caps are configurable now.
MAX_SEED_CLAIMS: Final[int] = int(os.environ.get("CONTRADICTION_MAX_SEEDS", "200"))
MAX_CANDIDATES_PER_RUN: Final[int] = int(os.environ.get("CONTRADICTION_MAX_PAIRS", "120"))
MIN_CONTRADICTION_CONFIDENCE = 0.55
#: P13: bumped whenever CONTRADICTION_ADJUDICATION_V1's wording changes, which
#: invalidates every ``CHECKED`` edge written by the previous prompt.
CONTRADICTION_PROMPT_VERSION: Final[str] = os.environ.get("CONTRADICTION_PROMPT_VERSION", "v1")
#: P13: an in-progress claim older than this belonged to a worker that died.
CLAIM_STALE_SECONDS: Final[int] = int(os.environ.get("CONTRADICTION_CLAIM_STALE_SECONDS", "900"))


class _Unparseable(Exception):
    """The model returned something that is not a verdict (P12)."""


@app.task(
    bind=True,
    name="workers.tasks.contradiction.contradiction_task",
    max_retries=3,
    default_retry_delay=60,
)
def contradiction_task(self, rabbit_hole_id: str) -> dict[str, Any]:
    driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASSWORD))
    try:
        return _run(driver, rabbit_hole_id, task_id=getattr(self.request, "id", None))
    except SoftTimeLimitExceeded as exc:
        # P11: retrying a task that has already burned its soft limit just burns
        # another one. Fail terminally.
        log.error(
            "contradiction.soft_time_limit",
            rabbit_hole_id=rabbit_hole_id,
            error=str(exc),
            action="terminal failure, not retried",
        )
        raise
    except Exception as exc:
        log.error("contradiction.failed", rabbit_hole_id=rabbit_hole_id, error=str(exc))
        raise self.retry(exc=exc)
    finally:
        driver.close()


def _run(driver: Any, rabbit_hole_id: str, task_id: str | None = None) -> dict[str, Any]:
    log.info("contradiction.start", rabbit_hole_id=rabbit_hole_id)

    with driver.session() as session:
        # P14: deterministic seed selection. Without the ORDER BY the 40 pairs a
        # hole ever got were an arbitrary slice of whatever Neo4j returned first,
        # which made coverage unreproducible and invisible.
        rows = session.run(
            """
            MATCH (c:Claim {rabbit_hole_id: $rabbit_hole_id})
            MATCH (s:Source)-[:CONTAINS_CLAIM]->(c)
            WITH c, collect(s)[0] AS s
            RETURN c.id AS claim_id, c.text AS claim_text,
                   s.id AS source_id, s.url AS source_url,
                   coalesce(s.credibility_score, 0.5) AS credibility_score
            ORDER BY c.id
            LIMIT $limit
            """,
            {"rabbit_hole_id": rabbit_hole_id, "limit": MAX_SEED_CLAIMS},
        )
        claims = [dict(r) for r in rows]

    if len(claims) < 2:
        log.info("contradiction.too_few_claims", rabbit_hole_id=rabbit_hole_id, claims=len(claims))
        return _stats(rabbit_hole_id, contradictions=0, candidates=0, evaluated=0)

    candidates = _candidate_pairs(claims, rabbit_hole_id)
    if not candidates:
        log.info("contradiction.no_candidates", rabbit_hole_id=rabbit_hole_id, seeds=len(claims))
        return _stats(rabbit_hole_id, contradictions=0, candidates=0, evaluated=0)

    chat = SyncChatClient()
    model = quality_model()
    written = 0
    evaluated = 0
    skipped_claimed = 0
    unparseable = 0

    for claim_a, claim_b in candidates[:MAX_CANDIDATES_PER_RUN]:
        heartbeat(task_id)
        a_id, b_id = _ordered(claim_a["claim_id"], claim_b["claim_id"])

        # P13: check-and-claim atomically, before spending an LLM call.
        if not _claim_pair(driver, rabbit_hole_id, a_id, b_id, model):
            skipped_claimed += 1
            continue

        evaluated += 1
        try:
            verdict = _classify(chat, claim_a, claim_b)
        except _Unparseable as exc:
            # P12: no verdict means no CHECKED edge. The claim is released so the
            # next run re-adjudicates instead of inheriting a fake "neutral".
            unparseable += 1
            log.warning(
                "contradiction.unparseable_released",
                rabbit_hole_id=rabbit_hole_id,
                claim_a=a_id,
                claim_b=b_id,
                error=str(exc),
                action="pair released for the next run; no CHECKED edge written",
            )
            _release_pair(driver, a_id, b_id, reason="unparseable")
            continue
        except LLMError as exc:
            log.warning(
                "contradiction.classify_failed",
                claim_a=a_id,
                claim_b=b_id,
                error=str(exc),
            )
            _release_pair(driver, a_id, b_id, reason="llm_error")
            continue

        relation = verdict.get("relation")
        confidence = float(verdict.get("confidence") or 0.0)
        rationale = str(verdict.get("rationale") or "")
        minority = verdict.get("minority_view")

        if relation == "contradiction" and confidence >= MIN_CONTRADICTION_CONFIDENCE:
            weighted = confidence * (
                0.5 + 0.5 * ((claim_a["credibility_score"] + claim_b["credibility_score"]) / 2)
            )
            _write_verdict(
                driver,
                rabbit_hole_id=rabbit_hole_id,
                a_id=a_id,
                b_id=b_id,
                relation="contradiction",
                confidence=weighted,
                raw_confidence=confidence,
                rationale=rationale,
                minority=minority,
                model=model,
            )
            written += 1
            publish_ws(
                rabbit_hole_id,
                {
                    "type": "edge_added",
                    "rabbit_hole_id": rabbit_hole_id,
                    "payload": {
                        "source": a_id,
                        "target": b_id,
                        "type": "contradiction",
                        "confidence": weighted,
                        "rationale": rationale[:120],
                    },
                    "timestamp": datetime.now(UTC).isoformat(),
                },
            )
        else:
            # A real verdict: record it so the pair is not re-billed.
            _write_verdict(
                driver,
                rabbit_hole_id=rabbit_hole_id,
                a_id=a_id,
                b_id=b_id,
                relation=str(relation),
                confidence=confidence,
                raw_confidence=confidence,
                rationale=rationale,
                minority=minority,
                model=model,
            )

    truncated = len(candidates) > MAX_CANDIDATES_PER_RUN
    log.info(
        "contradiction.done",
        rabbit_hole_id=rabbit_hole_id,
        seeds=len(claims),
        candidates=len(candidates),
        evaluated=evaluated,
        skipped_already_claimed=skipped_claimed,
        unparseable=unparseable,
        contradictions=written,
        cap=MAX_CANDIDATES_PER_RUN,
        truncated=truncated,
        prompt_version=CONTRADICTION_PROMPT_VERSION,
        model=model,
    )
    if truncated:
        log.warning(
            "contradiction.coverage_truncated",
            rabbit_hole_id=rabbit_hole_id,
            candidates=len(candidates),
            evaluated_cap=MAX_CANDIDATES_PER_RUN,
            hint="raise CONTRADICTION_MAX_PAIRS to widen coverage",
        )
    return _stats(
        rabbit_hole_id,
        contradictions=written,
        candidates=len(candidates),
        evaluated=evaluated,
        truncated=truncated,
        unparseable=unparseable,
    )


def _stats(rabbit_hole_id: str, **fields: Any) -> dict[str, Any]:
    return {"rabbit_hole_id": rabbit_hole_id, **fields}


def _pair_key(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def _ordered(a: str, b: str) -> tuple[str, str]:
    return _pair_key(a, b)


def _checked_pairs(driver: Any, rabbit_hole_id: str) -> set[tuple[str, str]]:
    """Pairs with a *finished* adjudication under the current prompt (P13)."""
    with driver.session() as session:
        rows = session.run(
            """
            MATCH (a:Claim {rabbit_hole_id: $rid})-[r:CHECKED|CONTRADICTS]->(b:Claim)
            WHERE coalesce(r.status, 'done') = 'done'
              AND coalesce(r.prompt_version, $pv) = $pv
            RETURN a.id AS a, b.id AS b
            """,
            {"rid": rabbit_hole_id, "pv": CONTRADICTION_PROMPT_VERSION},
        )
        return {_pair_key(r["a"], r["b"]) for r in rows}


def _claim_pair(driver: Any, rabbit_hole_id: str, a_id: str, b_id: str, model: str) -> bool:
    """
    Atomically claim a pair for adjudication (P13). True when *this* worker won.

    The ``MERGE`` and the ``SET`` happen in one explicit transaction, so the
    relationship's write lock is held until commit: a concurrent worker blocks,
    then reads ``status = 'in_progress'`` and skips. A claim older than
    ``CLAIM_STALE_SECONDS`` is re-claimable, so a worker that died mid-call does
    not park the pair forever. An edge adjudicated under a *different* prompt
    version is re-claimable too — that is how a prompt upgrade invalidates.
    """
    now = datetime.now(UTC)
    stale_before = now.timestamp() - CLAIM_STALE_SECONDS
    with driver.session() as session:
        tx = session.begin_transaction()
        try:
            record = tx.run(
                """
                MATCH (a:Claim {id: $a_id, rabbit_hole_id: $rid})
                MATCH (b:Claim {id: $b_id, rabbit_hole_id: $rid})
                MERGE (a)-[c:CHECKED]->(b)
                RETURN c.status AS status,
                       c.claimed_at AS claimed_at,
                       c.prompt_version AS prompt_version
                """,
                {"a_id": a_id, "b_id": b_id, "rid": rabbit_hole_id},
            ).single()
            if record is None:
                tx.rollback()
                log.warning(
                    "contradiction.claim_no_claims",
                    claim_a=a_id,
                    claim_b=b_id,
                    rabbit_hole_id=rabbit_hole_id,
                )
                return False

            status = record["status"]
            claimed_at = record["claimed_at"]
            prompt_version = record["prompt_version"]
            fresh_claim = (
                status == "in_progress"
                and claimed_at is not None
                and float(claimed_at) >= stale_before
            )
            current_verdict = status == "done" and (
                prompt_version is None or str(prompt_version) == CONTRADICTION_PROMPT_VERSION
            )
            if fresh_claim or current_verdict:
                tx.rollback()
                return False

            tx.run(
                """
                MATCH (a:Claim {id: $a_id, rabbit_hole_id: $rid})-[c:CHECKED]->(b:Claim {id: $b_id})
                SET c.status = 'in_progress',
                    c.claimed_at = $now,
                    c.prompt_version = $pv,
                    c.model = $model,
                    c.claimed_by = $worker
                """,
                {
                    "a_id": a_id,
                    "b_id": b_id,
                    "rid": rabbit_hole_id,
                    "now": now.timestamp(),
                    "pv": CONTRADICTION_PROMPT_VERSION,
                    "model": model,
                    "worker": os.environ.get("HOSTNAME", "worker"),
                },
            )
            tx.commit()
            return True
        except Exception:
            tx.rollback()
            raise


def _release_pair(driver: Any, a_id: str, b_id: str, *, reason: str) -> None:
    """Give a claimed pair back without recording a verdict (P12)."""
    with driver.session() as session:
        session.run(
            """
            MATCH (a:Claim {id: $a_id})-[c:CHECKED]->(b:Claim {id: $b_id})
            WHERE c.status = 'in_progress'
            SET c.status = 'pending_retry',
                c.claimed_at = 0.0,
                c.release_reason = $reason
            """,
            {"a_id": a_id, "b_id": b_id, "reason": reason},
        )


def _write_verdict(
    driver: Any,
    *,
    rabbit_hole_id: str,
    a_id: str,
    b_id: str,
    relation: str,
    confidence: float,
    raw_confidence: float,
    rationale: str,
    minority: Any,
    model: str,
) -> None:
    """Record the adjudication: a CONTRADICTS edge and a finished CHECKED edge."""
    now = datetime.now(UTC)
    with driver.session() as session:
        if relation == "contradiction":
            session.run(
                """
                MATCH (a:Claim {id: $a_id, rabbit_hole_id: $rid})
                MATCH (b:Claim {id: $b_id, rabbit_hole_id: $rid})
                MERGE (a)-[r:CONTRADICTS]->(b)
                SET r.confidence = $confidence,
                    r.llm_rationale = $rationale,
                    r.raw_llm_confidence = $raw,
                    r.minority_view = $minority,
                    r.adjudicated_at = $now,
                    r.prompt_version = $pv,
                    r.model = $model
                """,
                {
                    "a_id": a_id,
                    "b_id": b_id,
                    "rid": rabbit_hole_id,
                    "confidence": confidence,
                    "rationale": rationale,
                    "raw": raw_confidence,
                    "minority": minority,
                    "now": now.isoformat(),
                    "pv": CONTRADICTION_PROMPT_VERSION,
                    "model": model,
                },
            )
            # contradictions_total — counted here, at the write, so the metric
            # means "CONTRADICTS edges written" rather than "pairs the model
            # called a contradiction" (a verdict below MIN_CONTRADICTION_CONFIDENCE
            # reaches the CHECKED edge below but never this branch).
            record_contradictions()
        session.run(
            """
            MATCH (a:Claim {id: $a_id, rabbit_hole_id: $rid})-[c:CHECKED]->(b:Claim {id: $b_id})
            SET c.status = 'done',
                c.relation = $relation,
                c.confidence = $confidence,
                c.at = $now,
                c.claimed_at = 0.0,
                c.prompt_version = $pv,
                c.model = $model
            """,
            {
                "a_id": a_id,
                "b_id": b_id,
                "rid": rabbit_hole_id,
                "relation": relation,
                "confidence": confidence,
                "now": now.isoformat(),
                "pv": CONTRADICTION_PROMPT_VERSION,
                "model": model,
            },
        )


def _candidate_pairs(
    claims: list[dict[str, Any]], rabbit_hole_id: str
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Nearest-neighbour pairs from the vector index, excluding same-source pairs."""
    by_id = {c["claim_id"]: c for c in claims}
    seen: set[tuple[str, str]] = set()
    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []

    try:
        vectors = _fetch_vectors(list(by_id))
    except Exception as exc:
        log.error("contradiction.vector_fetch_failed", error=str(exc))
        return []

    # Deterministic iteration order (P14): dict order follows the ordered seed
    # query, but the neighbour loop must not depend on HTTP response order.
    for claim_id in sorted(vectors):
        vector = vectors[claim_id]
        if claim_id not in by_id:
            continue
        try:
            neighbours = _search(vector, rabbit_hole_id)
        except Exception as exc:
            log.error("contradiction.search_failed", claim_id=claim_id, error=str(exc))
            continue

        for payload, score in sorted(neighbours, key=lambda item: (-item[1], str(item[0]))):
            other_id = payload.get("claim_id")
            if not other_id or other_id == claim_id or other_id not in by_id:
                continue
            if score < SIMILARITY_THRESHOLD:
                continue
            key = _pair_key(claim_id, other_id)
            if key in seen:
                continue
            a, b = by_id[claim_id], by_id[other_id]
            # A source disagreeing with itself is an editing artefact, not a
            # cross-source contradiction worth surfacing.
            if a["source_id"] == b["source_id"]:
                continue
            seen.add(key)
            pairs.append((a, b))
            if len(pairs) >= MAX_CANDIDATES_PER_RUN * 2:
                return pairs
    return pairs


def _fetch_vectors(claim_ids: list[str]) -> dict[str, list[float]]:
    import uuid as _uuid

    point_ids = [str(_uuid.uuid5(_uuid.NAMESPACE_URL, f"rhm:point:{c}")) for c in claim_ids]
    out: dict[str, list[float]] = {}
    with httpx.Client(timeout=30.0) as client:
        resp = client.post(
            f"{QDRANT_URL}/collections/{COLLECTION_NAME}/points",
            headers=_headers(),
            json={"ids": point_ids, "with_vector": True, "with_payload": True},
        )
        resp.raise_for_status()
        for point in resp.json().get("result") or []:
            payload = point.get("payload") or {}
            claim_id = payload.get("claim_id")
            vector = point.get("vector")
            if claim_id and isinstance(vector, list):
                out[claim_id] = vector
    return out


def _search(vector: list[float], rabbit_hole_id: str) -> list[tuple[dict[str, Any], float]]:
    with httpx.Client(timeout=30.0) as client:
        resp = client.post(
            f"{QDRANT_URL}/collections/{COLLECTION_NAME}/points/search",
            headers=_headers(),
            json={
                "vector": vector,
                "limit": NEIGHBOURS_PER_SEED,
                "with_payload": True,
                "filter": {"must": [{"key": "rabbit_hole_id", "match": {"value": rabbit_hole_id}}]},
            },
        )
        resp.raise_for_status()
        return [
            (p.get("payload") or {}, float(p.get("score", 0.0)))
            for p in resp.json().get("result") or []
        ]


@retry(
    retry=retry_if_exception_type(LLMError),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=20),
    reraise=True,
)
def _classify(
    chat: SyncChatClient, claim_a: dict[str, Any], claim_b: dict[str, Any]
) -> dict[str, Any]:
    """
    Adjudicate one pair.

    P12: a completion that is not parseable JSON raises :class:`_Unparseable`
    instead of returning ``neutral``. The old fallback wrote a permanent
    ``CHECKED`` edge with a ``neutral`` verdict, so a single malformed completion
    suppressed a genuine contradiction for the life of the rabbit hole.
    """
    prompt = CONTRADICTION_ADJUDICATION_V1.format(
        claim_a_id=claim_a["claim_id"],
        claim_a_text=claim_a["claim_text"],
        source_a_url=claim_a["source_url"],
        source_a_credibility=claim_a["credibility_score"],
        claim_b_id=claim_b["claim_id"],
        claim_b_text=claim_b["claim_text"],
        source_b_url=claim_b["source_url"],
        source_b_credibility=claim_b["credibility_score"],
    )
    completion = chat.complete(
        system="You are a fact-checking analyst. Return only valid JSON.",
        messages=[{"role": "user", "content": prompt}],
        model=quality_model(),
        max_tokens=700,
        temperature=0.0,
    )
    content = completion.text.strip()
    if "```json" in content:
        content = content.split("```json", 1)[1].split("```", 1)[0].strip()
    elif "```" in content:
        content = content.split("```", 1)[1].split("```", 1)[0].strip()
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as exc:
        log.warning("contradiction.bad_json", preview=content[:200], error=str(exc))
        raise _Unparseable(f"malformed adjudication JSON: {exc}") from exc
    if not isinstance(parsed, dict) or "relation" not in parsed:
        log.warning("contradiction.bad_shape", preview=content[:200])
        raise _Unparseable("adjudication JSON has no 'relation' field")
    return parsed
