"""
Retrieval layer for RAG.

The original implementation was a single flat Qdrant ``search`` call with no
score floor, no lexical arm and no use of the graph at all — in a product whose
entire premise is a knowledge graph. This module replaces it with a genuine
hybrid retriever:

    dense (Qdrant)  ─┐
    lexical (Neo4j) ─┼─► Reciprocal Rank Fusion ─► graph expansion ─► rerank ─► budget
    graph 1-hop     ─┘

Design notes:

* **Stores are behind protocols.** ``ClaimRetriever`` depends on
  ``VectorStore`` / ``GraphStore`` interfaces, so the whole pipeline is testable
  with in-memory fakes and no running Qdrant or Neo4j.
* **Qdrant is called over REST via httpx**, not the SDK. The SDK's ``search``
  method was removed in 1.10+ in favour of ``query_points``, which is exactly the
  kind of drift that broke this repo once already. REST is stable.
* **Every score is explainable.** Results carry which arm found them and the
  fused score, so a bad answer can be debugged.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
import structlog

log = structlog.get_logger(__name__)

COLLECTION_NAME = "claims"
VECTOR_NAME = ""  # unnamed default vector

# Retrieval tuning. Exposed as module constants so tests can reason about them.
DENSE_LIMIT = 30
LEXICAL_LIMIT = 30
DENSE_SCORE_FLOOR = 0.25
RRF_K = 60
GRAPH_EXPANSION_SEEDS = 6
GRAPH_EXPANSION_PER_SEED = 4
FINAL_K = 12


@dataclass(slots=True)
class RetrievedClaim:
    """One candidate claim, with provenance back to its source."""

    claim_id: str
    text: str
    source_id: str
    source_url: str
    source_title: str | None = None
    source_type: str = "article"
    credibility_score: float | None = None
    confidence: float | None = None
    published_at: str | None = None

    # Scoring diagnostics
    dense_score: float | None = None
    lexical_score: float | None = None
    graph_score: float | None = None
    fused_score: float = 0.0
    found_by: list[str] = field(default_factory=list)

    def to_payload(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "text": self.text,
            "source_id": self.source_id,
            "source_url": self.source_url,
            "source_title": self.source_title,
            "source_type": self.source_type,
            "credibility_score": self.credibility_score,
            "confidence": self.confidence,
            "published_at": self.published_at,
        }


# ---------------------------------------------------------------------------
# Store interfaces
# ---------------------------------------------------------------------------


class VectorStore(Protocol):
    async def search(
        self,
        vector: list[float],
        *,
        rabbit_hole_id: str,
        limit: int,
        score_threshold: float | None = None,
    ) -> list[tuple[dict[str, Any], float]]: ...


class GraphStore(Protocol):
    async def lexical_claims(
        self, rabbit_hole_id: str, query: str, limit: int
    ) -> list[dict[str, Any]]: ...

    async def expand_claims(
        self, claim_ids: list[str], rabbit_hole_id: str, per_seed: int
    ) -> list[dict[str, Any]]: ...


# ---------------------------------------------------------------------------
# Qdrant over REST
# ---------------------------------------------------------------------------


class QdrantRestStore:
    """Minimal Qdrant REST client — search, upsert and collection bootstrap."""

    def __init__(self, url: str, api_key: str = "", timeout: float = 20.0) -> None:
        self._url = url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout

    def _headers(self) -> dict[str, str]:
        headers = {"content-type": "application/json"}
        if self._api_key:
            headers["api-key"] = self._api_key
        return headers

    async def ensure_collection(self, dimension: int) -> None:
        """
        Create the collection at the *configured* dimension and add the payload
        index the retriever filters on.

        Without the index, a filtered vector search degrades to a full scan; the
        original code created no index at all.
        """
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            head = await client.get(
                f"{self._url}/collections/{COLLECTION_NAME}", headers=self._headers()
            )
            if head.status_code == 404:
                resp = await client.put(
                    f"{self._url}/collections/{COLLECTION_NAME}",
                    headers=self._headers(),
                    json={"vectors": {"size": dimension, "distance": "Cosine"}},
                )
                resp.raise_for_status()
                log.info("qdrant.collection_created", dimension=dimension)
            elif head.status_code >= 400:
                head.raise_for_status()

            # Payload indexes are idempotent and cheap to re-assert.
            for field_name, schema in (
                ("rabbit_hole_id", "keyword"),
                ("source_id", "keyword"),
                ("source_type", "keyword"),
            ):
                await client.put(
                    f"{self._url}/collections/{COLLECTION_NAME}/index",
                    headers=self._headers(),
                    json={"field_name": field_name, "field_schema": schema},
                )

    async def upsert(self, points: list[dict[str, Any]]) -> None:
        if not points:
            return
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.put(
                f"{self._url}/collections/{COLLECTION_NAME}/points",
                headers=self._headers(),
                params={"wait": "true"},
                json={"points": points},
            )
            resp.raise_for_status()

    async def search(
        self,
        vector: list[float],
        *,
        rabbit_hole_id: str,
        limit: int,
        score_threshold: float | None = None,
    ) -> list[tuple[dict[str, Any], float]]:
        body: dict[str, Any] = {
            "vector": vector,
            "limit": limit,
            "with_payload": True,
            "filter": {
                "must": [
                    {"key": "rabbit_hole_id", "match": {"value": rabbit_hole_id}},
                ]
            },
        }
        if score_threshold is not None:
            body["score_threshold"] = score_threshold

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(
                f"{self._url}/collections/{COLLECTION_NAME}/points/search",
                headers=self._headers(),
                json=body,
            )
            if resp.status_code == 404:
                # Collection not created yet — no data, not an error.
                return []
            resp.raise_for_status()
            data = resp.json()

        out: list[tuple[dict[str, Any], float]] = []
        for point in data.get("result") or []:
            payload = point.get("payload") or {}
            out.append((payload, float(point.get("score", 0.0))))
        return out


# ---------------------------------------------------------------------------
# Neo4j lexical + graph expansion
# ---------------------------------------------------------------------------


class Neo4jGraphStore:
    """
    Lexical recall and 1-hop graph expansion over the claim graph.

    Both queries are label-anchored and parameterised. The lexical arm uses the
    full-text index declared in packages/graph-schema/constraints.cypher.
    """

    def __init__(self, run_query: Any) -> None:
        # Injected so this class has no import-time dependency on the driver.
        self._run_query = run_query

    async def lexical_claims(
        self, rabbit_hole_id: str, query: str, limit: int
    ) -> list[dict[str, Any]]:
        # Lucene syntax characters would otherwise throw off the parser.
        safe = re.sub(r'[+\-&|!(){}\[\]^"~*?:\\/]', " ", query).strip()
        if not safe:
            return []
        rows = await self._run_query(
            """
            CALL db.index.fulltext.queryNodes('claim_text_search', $q, {limit: $limit})
            YIELD node AS c, score
            WHERE c.rabbit_hole_id = $rabbit_hole_id
            MATCH (s:Source)-[:CONTAINS_CLAIM]->(c)
            RETURN c.id AS claim_id, c.text AS text, score,
                   c.confidence AS confidence,
                   s.id AS source_id, s.url AS source_url, s.title AS source_title,
                   s.source_type AS source_type, s.credibility_score AS credibility_score,
                   s.published_at AS published_at
            ORDER BY score DESC
            LIMIT $limit
            """,
            {"q": safe, "limit": limit, "rabbit_hole_id": rabbit_hole_id},
        )
        return rows

    async def expand_claims(
        self, claim_ids: list[str], rabbit_hole_id: str, per_seed: int
    ) -> list[dict[str, Any]]:
        """
        Pull in claims directly connected to the seed claims.

        This is the part a pure vector search cannot do: a claim that *contradicts*
        a retrieved claim is semantically close to its negation, so dense search
        often misses it. The graph knows the edge exists, so we follow it.
        """
        if not claim_ids:
            return []
        rows = await self._run_query(
            """
            MATCH (seed:Claim)
            WHERE seed.id IN $claim_ids AND seed.rabbit_hole_id = $rabbit_hole_id
            MATCH (seed)-[r:CONTRADICTS|SUPPORTS]-(c:Claim)
            WHERE c.rabbit_hole_id = $rabbit_hole_id
            MATCH (s:Source)-[:CONTAINS_CLAIM]->(c)
            WITH c, s, r, seed
            ORDER BY coalesce(r.confidence, 0.0) DESC
            RETURN DISTINCT c.id AS claim_id, c.text AS text,
                   coalesce(r.confidence, 0.5) AS graph_score,
                   c.confidence AS confidence,
                   s.id AS source_id, s.url AS source_url, s.title AS source_title,
                   s.source_type AS source_type, s.credibility_score AS credibility_score,
                   s.published_at AS published_at
            LIMIT $limit
            """,
            {
                "claim_ids": claim_ids,
                "rabbit_hole_id": rabbit_hole_id,
                "limit": per_seed * max(len(claim_ids), 1),
            },
        )
        return rows[: per_seed * max(len(claim_ids), 1)]


# ---------------------------------------------------------------------------
# Fusion + rerank
# ---------------------------------------------------------------------------


def _to_claim(payload: dict[str, Any]) -> RetrievedClaim | None:
    claim_id = str(payload.get("claim_id") or "")
    if not claim_id:
        return None
    return RetrievedClaim(
        claim_id=claim_id,
        text=str(payload.get("text") or ""),
        source_id=str(payload.get("source_id") or ""),
        source_url=str(payload.get("source_url") or ""),
        source_title=payload.get("source_title"),
        source_type=str(payload.get("source_type") or "article"),
        credibility_score=_as_float(payload.get("credibility_score")),
        confidence=_as_float(payload.get("confidence")),
        published_at=_as_str(payload.get("published_at")),
    )


def _as_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _as_str(value: Any) -> str | None:
    return None if value is None else str(value)


def reciprocal_rank_fusion(
    ranked_lists: dict[str, list[RetrievedClaim]], k: int = RRF_K
) -> list[RetrievedClaim]:
    """
    Fuse several ranked lists into one, using RRF.

    RRF is used instead of score normalisation because dense cosine scores and
    Lucene relevance scores live on incomparable scales; fusing on rank avoids
    having to invent a mapping between them.
    """
    fused: dict[str, RetrievedClaim] = {}
    for arm, items in ranked_lists.items():
        for rank, claim in enumerate(items):
            entry = fused.get(claim.claim_id)
            if entry is None:
                entry = claim
                fused[claim.claim_id] = entry
            entry.fused_score += 1.0 / (k + rank + 1)
            if arm not in entry.found_by:
                entry.found_by.append(arm)
    return sorted(fused.values(), key=lambda c: c.fused_score, reverse=True)


def rerank(claims: list[RetrievedClaim], query: str) -> list[RetrievedClaim]:
    """
    A cheap, deterministic rerank on top of the fused order.

    No cross-encoder is assumed available, so the signal is: lexical overlap with
    the query, source credibility, and the extractor's own confidence. Weights are
    small and additive so the fused order still dominates.
    """
    terms = set(re.findall(r"[a-z0-9]{3,}", query.lower()))
    for claim in claims:
        bonus = 0.0
        if terms:
            text_terms = set(re.findall(r"[a-z0-9]{3,}", claim.text.lower()))
            if text_terms:
                bonus += 0.35 * (len(terms & text_terms) / len(terms))
        if claim.credibility_score is not None:
            bonus += 0.20 * max(0.0, min(1.0, claim.credibility_score))
        if claim.confidence is not None:
            bonus += 0.15 * max(0.0, min(1.0, claim.confidence))
        if "graph" in claim.found_by:
            bonus += 0.10  # explicit relationship to something already relevant
        claim.fused_score += bonus
    return sorted(claims, key=lambda c: c.fused_score, reverse=True)


def _estimate_tokens(text: str) -> int:
    # ~4 chars per token is close enough for budgeting; erring high is safe.
    return max(1, math.ceil(len(text) / 4))


def fit_to_budget(claims: list[RetrievedClaim], budget_tokens: int) -> list[RetrievedClaim]:
    """Take claims in ranked order until the context budget is spent."""
    used = 0
    kept: list[RetrievedClaim] = []
    for claim in claims:
        cost = _estimate_tokens(claim.text) + 40  # header + source line
        if used + cost > budget_tokens:
            break
        used += cost
        kept.append(claim)
    return kept


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


class ClaimRetriever:
    """Hybrid retriever: dense + lexical + graph expansion, fused and reranked."""

    def __init__(
        self,
        vector_store: VectorStore,
        graph_store: GraphStore,
        embedder: Any,
        *,
        context_budget_tokens: int = 6000,
    ) -> None:
        self._vectors = vector_store
        self._graph = graph_store
        self._embedder = embedder
        self._budget = context_budget_tokens

    async def retrieve(self, rabbit_hole_id: str, query: str) -> list[RetrievedClaim]:
        vector = await self._embedder.embed_query(query)

        dense_rows = await self._vectors.search(
            vector,
            rabbit_hole_id=rabbit_hole_id,
            limit=DENSE_LIMIT,
            score_threshold=DENSE_SCORE_FLOOR,
        )
        dense: list[RetrievedClaim] = []
        for payload, score in dense_rows:
            claim = _to_claim(payload)
            if claim is not None:
                claim.dense_score = score
                dense.append(claim)

        lexical_rows = await self._graph.lexical_claims(rabbit_hole_id, query, LEXICAL_LIMIT)
        lexical: list[RetrievedClaim] = []
        for row in lexical_rows:
            claim = _to_claim(row)
            if claim is not None:
                claim.lexical_score = _as_float(row.get("score"))
                lexical.append(claim)

        # Graph expansion is seeded from the strongest dense hits — following
        # edges from a weak seed just drags in noise.
        seeds = [c.claim_id for c in dense[:GRAPH_EXPANSION_SEEDS]]
        graph_rows = await self._graph.expand_claims(
            seeds, rabbit_hole_id, GRAPH_EXPANSION_PER_SEED
        )
        graph: list[RetrievedClaim] = []
        for row in graph_rows:
            claim = _to_claim(row)
            if claim is not None:
                claim.graph_score = _as_float(row.get("graph_score"))
                graph.append(claim)

        fused = reciprocal_rank_fusion({"dense": dense, "lexical": lexical, "graph": graph})
        if not fused:
            return []

        ranked = rerank(fused, query)
        kept = fit_to_budget(ranked[:FINAL_K], self._budget)

        log.info(
            "rag.retrieve",
            rabbit_hole_id=rabbit_hole_id,
            dense=len(dense),
            lexical=len(lexical),
            graph=len(graph),
            fused=len(fused),
            kept=len(kept),
        )
        return kept
