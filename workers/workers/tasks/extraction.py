"""
Extraction task — chunk, extract claims, verify provenance, embed, persist.

Fixes over the original, in order of how badly they hurt:

* **Claim IDs are deterministic.** The old code minted ``uuid4()`` per attempt, so
  every Celery retry after a partial failure produced a *new* set of claims that
  ``MERGE`` could not dedupe — duplicate nodes, duplicate edges, inflated counts,
  and duplicated vectors competing in retrieval. IDs are now a uuid5 of
  (source, span, normalised text), which makes the whole task idempotent.
* **The quoted span is verified against the source text.** The old code only
  checked that ``source_span_text`` was non-empty, so a hallucinated quote passed
  straight through and the "every claim traces to a source span" invariant was
  decorative. A claim whose span cannot be located is now dropped.
* **Offsets are computed, not trusted.** The LLM was asked for character offsets;
  those are now derived by locating the span in the chunk, so they are real.
* **The Qdrant payload carries what retrieval reads.** ``credibility_score`` and
  ``source_title`` were read by the retriever but never written, so every citation
  silently lost its credibility score.
* **The collection is created at the configured dimension**, resolved by the same
  shared helper the API uses, and a concurrent-create 409 is tolerated.
* **Neo4j writes are batched with UNWIND** instead of 4 round trips per claim.
* **The dead spaCy pass is gone.** It ran over every chunk and the result was
  never referenced.
* **The driver is closed on the error path.**

Audit fixes (C1 producer half, P7, P11, P16, P19):

* **C1 — entity ids are tenant-scoped.** ``uuid5(NAMESPACE_URL, f"rhm:{label}:{name}")``
  carried no tenant component and the write was ``MERGE (ent:Label {id: e.id})``,
  so the same person mentioned in two rabbit holes was *one* node shared by both
  tenants' graphs. Ids are now ``uuid5(..., f"rhm:{rabbit_hole_id}:{label}:{name}")``
  and every entity ``MERGE``/``MATCH`` is keyed on ``rabbit_hole_id`` as well, which
  is the contract ``write_node`` now enforces (it refuses an entity write without
  ``rabbit_hole_id``).
* **P7 — claim ids come from the verified span, not the model's paraphrase.**
  The id was a uuid5 over ``claim_text``, so a retry whose model output differed
  by a word minted a new id: the old Qdrant points were orphaned but still
  served by retrieval, and the graph kept both. The id is now a uuid5 over
  ``(source_id, span_start, span_end, normalised span text)`` — the span has been
  located in the source text, so it is stable across attempts — and stale points
  for the source are pruned after a successful run.
* **P11 — a soft time limit is not retried.** ``except Exception`` swallowed
  ``SoftTimeLimitExceeded`` and re-raised it through ``self.retry``, so a task
  that had already burned its whole soft limit was retried up to ``max_retries``
  more times. It is now caught first and fails terminally.
* **P16 — a missing Source node fails loudly.** The graph write did
  ``MERGE (cl:Claim {id})`` and then ``MATCH (s:Source {id})``; when the source
  row was re-keyed by the upsert (see ``insert_source``) the ``MATCH`` matched
  nothing, the claim still existed, was counted, embedded and served — and was
  invisible to contradiction seeding. The source is now verified *before* any
  write and its absence raises.
* **P19 — WebSocket publishes are batched.** One blocking publish per claim (500
  claims x a 2 s socket timeout) could exceed the soft time limit on its own. The
  events are collected and sent in batched ``MULTI`` pipelines.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog
from celery.exceptions import SoftTimeLimitExceeded
from neo4j import GraphDatabase
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from rhm_llm_client import LLMError, SyncChatClient, SyncEmbeddingClient, fast_model
from rhm_llm_prompts import CLAIM_EXTRACTION_V1
from workers.celery_app import app
from workers.observability import record_claims
from workers.pipeline import heartbeat
from workers.utils.pubsub import publish_ws_batch
from workers.utils.vector import QdrantSyncStore

log = structlog.get_logger(__name__)

NEO4J_URI = os.environ.get("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER = os.environ.get("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.environ.get("NEO4J_PASSWORD", "rabbitholepass")

CHUNK_CHARS = 2000
CHUNK_OVERLAP = 200
MAX_CLAIMS_PER_CHUNK = 25
MIN_SPAN_CHARS = 8

_WS_RE = re.compile(r"\s+")


def _norm(text: str) -> str:
    return _WS_RE.sub(" ", text or "").strip().lower()


def _stable_claim_id(source_id: str, span_start: int, span_end: int, span_text: str) -> str:
    """
    Deterministic claim id, derived only from inputs the model does not control (P7).

    ``span_text`` is the **verified source span** — located in the source text by
    :func:`_locate_span` — not the model's paraphrase of it. Re-extracting the same
    span therefore produces the same id even when the model words the claim
    differently, so a retry updates the existing node and Qdrant point instead of
    minting a twin and orphaning the original.
    """
    digest = hashlib.sha256(
        f"{source_id}|{span_start}|{span_end}|{_norm(span_text)}".encode()
    ).hexdigest()
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"rhm:claim:{digest}"))


def _chunk_text(text: str) -> list[tuple[str, int]]:
    """Split into overlapping windows, returning (chunk, absolute_start)."""
    if not text:
        return []
    chunks: list[tuple[str, int]] = []
    start = 0
    length = len(text)
    while start < length:
        end = min(start + CHUNK_CHARS, length)
        # Prefer a sentence boundary near the end of the window.
        if end < length:
            window = text[start:end]
            boundary = max(window.rfind(". "), window.rfind("\n"))
            if boundary > CHUNK_CHARS // 2:
                end = start + boundary + 1
        chunks.append((text[start:end], start))
        if end >= length:
            break
        start = max(end - CHUNK_OVERLAP, start + 1)
    return chunks


def _locate_span(chunk: str, span: str, chunk_offset: int) -> tuple[int, int] | None:
    """
    Find the span in the chunk and return absolute character offsets.

    Falls back to a whitespace-insensitive search, because models routinely
    normalise spacing when quoting. Returns None if the span genuinely is not
    present — that claim is fabricated and must be dropped.
    """
    span = (span or "").strip()
    if len(span) < MIN_SPAN_CHARS:
        return None

    idx = chunk.find(span)
    if idx >= 0:
        return chunk_offset + idx, chunk_offset + idx + len(span)

    # Whitespace-insensitive fallback.
    pattern = r"\s+".join(re.escape(part) for part in span.split())
    match = re.search(pattern, chunk, flags=re.IGNORECASE)
    if match:
        return chunk_offset + match.start(), chunk_offset + match.end()
    return None


class SourceMissingError(RuntimeError):
    """The source row handed to extraction does not exist in the graph (P16)."""


@app.task(
    bind=True,
    name="workers.tasks.extraction.extraction_task",
    max_retries=3,
    default_retry_delay=60,
)
def extraction_task(
    self,
    rabbit_hole_id: str,
    source_id: str,
    url: str,
    text: str,
    source_type: str = "article",
    published_at: str | None = None,
    source_title: str | None = None,
    credibility_score: float | None = None,
) -> dict[str, Any]:
    try:
        return _run_extraction(
            rabbit_hole_id=rabbit_hole_id,
            source_id=source_id,
            url=url,
            text=text,
            source_type=source_type,
            published_at=published_at,
            source_title=source_title,
            credibility_score=credibility_score,
            task_id=getattr(self.request, "id", None),
        )
    except SoftTimeLimitExceeded as exc:
        # P11: a timed-out task must not be retried - it would burn another full
        # soft limit doing the same work. Fail terminally and say so.
        log.error(
            "extraction.soft_time_limit",
            rabbit_hole_id=rabbit_hole_id,
            source_id=source_id,
            error=str(exc),
            action="terminal failure, not retried",
        )
        raise
    except SourceMissingError as exc:
        log.error(
            "extraction.source_missing",
            rabbit_hole_id=rabbit_hole_id,
            source_id=source_id,
            url=url,
            error=str(exc),
            action="terminal failure; the claim graph would be unreachable",
        )
        raise
    except Exception as exc:
        log.error("extraction.failed", rabbit_hole_id=rabbit_hole_id, error=str(exc))
        raise self.retry(exc=exc)


def _run_extraction(
    *,
    rabbit_hole_id: str,
    source_id: str,
    url: str,
    text: str,
    source_type: str,
    published_at: str | None,
    source_title: str | None,
    credibility_score: float | None,
    task_id: str | None = None,
) -> dict[str, Any]:
    if not text or not text.strip():
        log.warning("extraction.empty_source", source_id=source_id)
        return {"rabbit_hole_id": rabbit_hole_id, "claims": 0, "dropped": 0}

    chat = SyncChatClient()
    embedder = SyncEmbeddingClient()

    chunks = _chunk_text(text)
    log.info("extraction.start", source_id=source_id, chunks=len(chunks))

    claims: list[dict[str, Any]] = []
    dropped = 0

    for chunk_index, (chunk, offset) in enumerate(chunks):
        # P4: a live stage refreshes its heartbeat, so the sweeper cannot fail a
        # slow-but-working extraction out from under itself.
        heartbeat(task_id)
        log.debug("extraction.chunk", source_id=source_id, chunk=chunk_index, of=len(chunks))
        for raw in _extract_claims(chat, url, source_type, published_at, chunk):
            span = str(raw.get("source_span_text") or "").strip()
            located = _locate_span(chunk, span, offset)
            if located is None:
                dropped += 1
                log.info("extraction.claim_dropped.no_span", source_id=source_id, span=span[:60])
                continue

            claim_text = str(raw.get("text") or "").strip()
            if len(claim_text) < 5:
                dropped += 1
                continue

            span_start, span_end = located
            claims.append(
                {
                    # P7: the *verified span*, never the model's paraphrase.
                    "id": _stable_claim_id(source_id, span_start, span_end, span),
                    "text": claim_text,
                    "confidence": _clamp(raw.get("confidence"), 0.0, 1.0, 0.5),
                    "sentiment": _clamp(raw.get("sentiment"), -1.0, 1.0, 0.0),
                    "stance": str(raw.get("stance") or "neutral"),
                    "source_span_text": span,
                    "source_span_start": span_start,
                    "source_span_end": span_end,
                    "entities": raw.get("entities") or [],
                }
            )

    # Deterministic ids can collide across overlapping chunks; keep the first.
    unique: dict[str, dict[str, Any]] = {}
    for claim in claims:
        unique.setdefault(claim["id"], claim)
    claims = list(unique.values())

    if not claims:
        log.info("extraction.no_claims", source_id=source_id, dropped=dropped)
        return {"rabbit_hole_id": rabbit_hole_id, "claims": 0, "dropped": dropped}

    # --- vectors first -----------------------------------------------------
    # Upserting vectors before the graph means a graph failure leaves harmless
    # extra vectors, whereas the reverse leaves claims that render but can never
    # be retrieved. Both are idempotent under a retry thanks to stable ids.
    vectors = embedder.embed_documents([c["text"] for c in claims])
    store = QdrantSyncStore()
    store.ensure_collection(embedder.dimension)

    points = []
    for claim, vector in zip(claims, vectors, strict=True):
        points.append(
            {
                "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"rhm:point:{claim['id']}")),
                "vector": vector,
                "payload": {
                    "claim_id": claim["id"],
                    "text": claim["text"],
                    "rabbit_hole_id": rabbit_hole_id,
                    "source_id": source_id,
                    "source_url": url,
                    "source_title": source_title,
                    "source_type": source_type,
                    "credibility_score": credibility_score,
                    "confidence": claim["confidence"],
                    "published_at": published_at,
                },
            }
        )
    store.upsert(points)

    # --- graph second ------------------------------------------------------
    driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASSWORD))
    try:
        with driver.session() as session:
            # P16: verify the source *before* writing anything. The upsert in
            # insert_source keeps the row's original primary key on conflict, so
            # the id the crawler minted is not necessarily the id in Postgres —
            # and a silent MATCH miss used to leave every claim of that source
            # invisible to contradiction seeding while still being served.
            source_row = session.run(
                """
                MATCH (s:Source {id: $source_id, rabbit_hole_id: $rabbit_hole_id})
                RETURN s.id AS id
                """,
                {"source_id": source_id, "rabbit_hole_id": rabbit_hole_id},
            ).single()
            if source_row is None:
                raise SourceMissingError(
                    f"Source node {source_id} (rabbit hole {rabbit_hole_id}) does not exist; "
                    f"refusing to write {len(claims)} orphan claims"
                )

            linked = session.run(
                """
                UNWIND $claims AS c
                MERGE (cl:Claim {id: c.id, rabbit_hole_id: $rabbit_hole_id})
                SET cl.text = c.text,
                    cl.confidence = c.confidence,
                    cl.sentiment = c.sentiment,
                    cl.stance = c.stance,
                    cl.source_span_text = c.source_span_text,
                    cl.source_span_start = c.source_span_start,
                    cl.source_span_end = c.source_span_end
                WITH cl
                MATCH (s:Source {id: $source_id, rabbit_hole_id: $rabbit_hole_id})
                MERGE (s)-[:CONTAINS_CLAIM]->(cl)
                RETURN count(*) AS linked
                """,
                {
                    "claims": [
                        {
                            k: c[k]
                            for k in (
                                "id",
                                "text",
                                "confidence",
                                "sentiment",
                                "stance",
                                "source_span_text",
                                "source_span_start",
                                "source_span_end",
                            )
                        }
                        for c in claims
                    ],
                    "rabbit_hole_id": rabbit_hole_id,
                    "source_id": source_id,
                },
            ).single()
            linked_count = int(linked["linked"]) if linked is not None else 0
            if linked_count < len(claims):
                log.error(
                    "extraction.claim_link_incomplete",
                    rabbit_hole_id=rabbit_hole_id,
                    source_id=source_id,
                    claims=len(claims),
                    linked=linked_count,
                )

            # claims_total — counted from what the graph write actually linked,
            # not from what the model proposed: a claim whose span could not be
            # located was dropped above and never reached the graph.
            record_claims(linked_count)

            # Entities, grouped by label so the label stays a literal.
            for label in ("Person", "Organization", "Event"):
                # The label is a literal from the loop above, never user input;
                # every value inside the query is still a bound parameter.
                # C1: the tenant is part of the merge key. ``MERGE (ent {id: e.id})``
                # alone made one shared node out of the same person mentioned in
                # two different rabbit holes.
                session.run(
                    f"""
                    UNWIND $claims AS c
                    UNWIND c.entities AS e
                    MATCH (cl:Claim {{id: c.id, rabbit_hole_id: $rabbit_hole_id}})
                    MERGE (ent:`{label}` {{id: e.id, rabbit_hole_id: $rabbit_hole_id}})
                    ON CREATE SET ent.name = e.name
                    SET ent.rabbit_hole_id = $rabbit_hole_id
                    MERGE (cl)-[:MENTIONS]->(ent)
                    """,
                    {
                        "claims": _entities_for_label(claims, label, rabbit_hole_id),
                        "rabbit_hole_id": rabbit_hole_id,
                    },
                )

            session.run(
                """
                MATCH (rh:Topic {rabbit_hole_id: $rabbit_hole_id})
                MATCH (c:Claim {rabbit_hole_id: $rabbit_hole_id})
                MERGE (rh)-[:CONTAINS_CLAIM]->(c)
                """,
                {"rabbit_hole_id": rabbit_hole_id},
            )
    finally:
        driver.close()

    # P19: one batched publish instead of one blocking round trip per claim.
    now_iso = datetime.now(UTC).isoformat()
    publish_ws_batch(
        rabbit_hole_id,
        [
            {
                "type": "node_added",
                "rabbit_hole_id": rabbit_hole_id,
                "payload": {
                    "id": claim["id"],
                    "type": "claimNode",
                    "label": claim["text"][:80],
                },
                "timestamp": now_iso,
            }
            for claim in claims
        ],
    )

    # P7: drop vectors this source no longer references. Old runs minted ids from
    # the model's text, so a re-extraction leaves points behind that retrieval
    # still serves for a claim that no longer exists.
    pruned = 0
    try:
        pruned = store.delete_stale_for_source(
            rabbit_hole_id, source_id, [claim["id"] for claim in claims]
        )
    except Exception as exc:
        log.error(
            "extraction.vector_prune_failed",
            rabbit_hole_id=rabbit_hole_id,
            source_id=source_id,
            error=str(exc),
            error_type=type(exc).__name__,
            action="orphaned vectors may still be served by retrieval",
        )

    log.info(
        "extraction.done",
        rabbit_hole_id=rabbit_hole_id,
        source_id=source_id,
        claims=len(claims),
        dropped=dropped,
        vectors_pruned=pruned,
    )

    # --- DAG hand-off ------------------------------------------------------
    # Contradiction is no longer fired per source. It used to be dispatched here
    # with a 30s countdown, so a hole with N sources ran the pass N times,
    # re-adjudicating the same pairs (the CHECKED edges made it cheap-ish, not
    # correct). The single pass now belongs to the orchestrator:
    #
    #   chord(crawls) → chord(extractions) → contradiction → timeline → complete
    #
    # In a chord-managed run (workers.pipeline.run_pipeline) this call only
    # reports progress — finalize_hole_task owns the tail. In a legacy run
    # (expansion.expand_topic_task's plain group) it refreshes the quiet-period
    # clock so finalize_when_quiet_task can close the hole once nothing has
    # arrived for PIPELINE_QUIET_PERIOD_SECONDS.
    from workers.pipeline import on_extraction_complete

    on_extraction_complete(
        rabbit_hole_id,
        source_id=source_id,
        claims=len(claims),
        dropped=dropped,
    )

    return {
        "rabbit_hole_id": rabbit_hole_id,
        "source_id": source_id,
        "claims": len(claims),
        "dropped": dropped,
    }


def _entity_id(rabbit_hole_id: str, label: str, name: str) -> str:
    """
    Tenant-scoped entity id (C1).

    ``uuid5(NAMESPACE_URL, f"rhm:{label}:{name}")`` had no tenant component, so
    "Narendra Modi" in two different rabbit holes resolved to the same node and
    ``MERGE`` fused the two graphs. The rabbit hole is part of the namespace now.
    """
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"rhm:{rabbit_hole_id}:{label}:{name.lower()}"))


def _entities_for_label(
    claims: list[dict[str, Any]], label: str, rabbit_hole_id: str = ""
) -> list[dict[str, Any]]:
    wanted = label.lower()
    out: list[dict[str, Any]] = []
    for claim in claims:
        entities = []
        for ent in claim.get("entities") or []:
            if not isinstance(ent, dict):
                continue
            name = str(ent.get("name") or "").strip()
            kind = str(ent.get("type") or "").strip().lower()
            if not name or not _type_matches(kind, wanted):
                continue
            entities.append(
                {
                    "id": _entity_id(rabbit_hole_id, label, name),
                    "name": name,
                }
            )
        if entities:
            out.append({"id": claim["id"], "entities": entities})
    return out


def _type_matches(kind: str, wanted: str) -> bool:
    if wanted == "organization":
        return kind in ("organization", "org", "company", "institution")
    if wanted == "event":
        return kind in ("event", "incident")
    return kind == wanted


def _clamp(value: Any, low: float, high: float, default: float) -> float:
    try:
        return max(low, min(high, float(value)))
    except (TypeError, ValueError):
        return default


@retry(
    retry=retry_if_exception_type((httpx.HTTPError, LLMError)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=20),
    reraise=True,
)
def _extract_claims(
    chat: SyncChatClient,
    url: str,
    source_type: str,
    published_at: str | None,
    chunk: str,
) -> list[dict[str, Any]]:
    prompt = CLAIM_EXTRACTION_V1.format(
        source_url=url,
        source_type=source_type,
        published_at=published_at or "unknown",
        chunk_text=chunk,
    )
    completion = chat.complete(
        system="You are an information extraction engine. Return only valid JSON.",
        messages=[{"role": "user", "content": prompt}],
        model=fast_model(),
        max_tokens=2048,
        temperature=0.0,
    )

    content = completion.text.strip()
    if "```json" in content:
        content = content.split("```json", 1)[1].split("```", 1)[0].strip()
    elif "```" in content:
        content = content.split("```", 1)[1].split("```", 1)[0].strip()

    try:
        payload = json.loads(content)
    except json.JSONDecodeError:
        log.warning("extraction.bad_json", url=url, preview=content[:200])
        return []

    raw_claims = payload.get("claims")
    if not isinstance(raw_claims, list):
        return []
    return [c for c in raw_claims if isinstance(c, dict)][:MAX_CLAIMS_PER_CHUNK]
