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
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog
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
from workers.utils.pubsub import publish_ws
from workers.utils.vector import COLLECTION_NAME, QDRANT_URL, _headers

log = structlog.get_logger(__name__)

NEO4J_URI = os.environ.get("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER = os.environ.get("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.environ.get("NEO4J_PASSWORD", "rabbitholepass")

SIMILARITY_THRESHOLD = 0.62
MAX_SEED_CLAIMS = 60
NEIGHBOURS_PER_SEED = 6
MAX_CANDIDATES_PER_RUN = 40
MIN_CONTRADICTION_CONFIDENCE = 0.55


@app.task(
    bind=True,
    name="workers.tasks.contradiction.contradiction_task",
    max_retries=3,
    default_retry_delay=60,
)
def contradiction_task(self, rabbit_hole_id: str) -> dict[str, Any]:
    driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASSWORD))
    try:
        return _run(driver, rabbit_hole_id)
    except Exception as exc:
        log.error("contradiction.failed", rabbit_hole_id=rabbit_hole_id, error=str(exc))
        raise self.retry(exc=exc)
    finally:
        driver.close()


def _run(driver: Any, rabbit_hole_id: str) -> dict[str, Any]:
    log.info("contradiction.start", rabbit_hole_id=rabbit_hole_id)

    with driver.session() as session:
        rows = session.run(
            """
            MATCH (c:Claim {rabbit_hole_id: $rabbit_hole_id})
            MATCH (s:Source)-[:CONTAINS_CLAIM]->(c)
            WITH c, collect(s)[0] AS s
            RETURN c.id AS claim_id, c.text AS claim_text,
                   s.id AS source_id, s.url AS source_url,
                   coalesce(s.credibility_score, 0.5) AS credibility_score
            LIMIT $limit
            """,
            {"rabbit_hole_id": rabbit_hole_id, "limit": MAX_SEED_CLAIMS},
        )
        claims = [dict(r) for r in rows]

    if len(claims) < 2:
        log.info("contradiction.too_few_claims", rabbit_hole_id=rabbit_hole_id)
        return {"rabbit_hole_id": rabbit_hole_id, "contradictions": 0, "evaluated": 0}

    candidates = _candidate_pairs(claims, rabbit_hole_id)
    if not candidates:
        return {"rabbit_hole_id": rabbit_hole_id, "contradictions": 0, "evaluated": 0}

    # Drop pairs already adjudicated on a previous run.
    already = _checked_pairs(driver, rabbit_hole_id)
    fresh = [p for p in candidates if _pair_key(p[0]["claim_id"], p[1]["claim_id"]) not in already]
    log.info(
        "contradiction.candidates",
        rabbit_hole_id=rabbit_hole_id,
        candidates=len(candidates),
        already_checked=len(already),
        fresh=len(fresh),
    )

    chat = SyncChatClient()
    written = 0
    evaluated = 0

    with driver.session() as session:
        for claim_a, claim_b in fresh[:MAX_CANDIDATES_PER_RUN]:
            evaluated += 1
            try:
                verdict = _classify(chat, claim_a, claim_b)
            except LLMError as exc:
                log.warning(
                    "contradiction.classify_failed",
                    claim_a=claim_a["claim_id"],
                    error=str(exc),
                )
                continue

            a_id, b_id = _ordered(claim_a["claim_id"], claim_b["claim_id"])
            relation = verdict.get("relation")
            confidence = float(verdict.get("confidence") or 0.0)

            if relation == "contradiction" and confidence >= MIN_CONTRADICTION_CONFIDENCE:
                weighted = confidence * (
                    0.5 + 0.5 * ((claim_a["credibility_score"] + claim_b["credibility_score"]) / 2)
                )
                session.run(
                    """
                    MATCH (a:Claim {id: $a_id})
                    MATCH (b:Claim {id: $b_id})
                    MERGE (a)-[r:CONTRADICTS]->(b)
                    SET r.confidence = $confidence,
                        r.llm_rationale = $rationale,
                        r.raw_llm_confidence = $raw,
                        r.minority_view = $minority,
                        r.adjudicated_at = $now
                    """,
                    {
                        "a_id": a_id,
                        "b_id": b_id,
                        "confidence": weighted,
                        "rationale": verdict.get("rationale") or "",
                        "raw": confidence,
                        "minority": verdict.get("minority_view"),
                        "now": datetime.now(UTC).isoformat(),
                    },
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
                            "rationale": (verdict.get("rationale") or "")[:120],
                        },
                        "timestamp": datetime.now(UTC).isoformat(),
                    },
                )
            else:
                # Record that this pair was evaluated, so it is not re-billed.
                session.run(
                    """
                    MATCH (a:Claim {id: $a_id})
                    MATCH (b:Claim {id: $b_id})
                    MERGE (a)-[c:CHECKED]->(b)
                    SET c.relation = $relation, c.at = $now
                    """,
                    {
                        "a_id": a_id,
                        "b_id": b_id,
                        "relation": str(relation),
                        "now": datetime.now(UTC).isoformat(),
                    },
                )

    log.info(
        "contradiction.done",
        rabbit_hole_id=rabbit_hole_id,
        evaluated=evaluated,
        contradictions=written,
    )
    return {
        "rabbit_hole_id": rabbit_hole_id,
        "contradictions": written,
        "evaluated": evaluated,
    }


def _pair_key(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def _ordered(a: str, b: str) -> tuple[str, str]:
    return _pair_key(a, b)


def _checked_pairs(driver: Any, rabbit_hole_id: str) -> set[tuple[str, str]]:
    with driver.session() as session:
        rows = session.run(
            """
            MATCH (a:Claim {rabbit_hole_id: $rid})-[r:CHECKED|CONTRADICTS]->(b:Claim)
            RETURN a.id AS a, b.id AS b
            """,
            {"rid": rabbit_hole_id},
        )
        return {_pair_key(r["a"], r["b"]) for r in rows}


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

    for claim_id, vector in vectors.items():
        if claim_id not in by_id:
            continue
        try:
            neighbours = _search(vector, rabbit_hole_id)
        except Exception as exc:
            log.error("contradiction.search_failed", claim_id=claim_id, error=str(exc))
            continue

        for payload, score in neighbours:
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
                "filter": {
                    "must": [{"key": "rabbit_hole_id", "match": {"value": rabbit_hole_id}}]
                },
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
        return json.loads(content)
    except json.JSONDecodeError:
        log.warning("contradiction.bad_json", preview=content[:200])
        return {"relation": "neutral", "confidence": 0.0, "rationale": ""}
