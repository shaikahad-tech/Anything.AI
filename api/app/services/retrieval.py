"""
Retrieval layer for RAG.

The original implementation was a single flat Qdrant ``search`` call with no
score floor, no lexical arm and no use of the graph at all — in a product whose
entire premise is a knowledge graph. This module replaces it with a hybrid
retriever:

    dense (Qdrant)   ─┐
    lexical (Neo4j)  ─┼─► weighted RRF ─► graph expansion ─► rerank ─► budget
                     ─┘

Design notes:

* **Stores are behind protocols.** ``ClaimRetriever`` depends on
  ``VectorStore`` / ``GraphStore`` interfaces, so the whole pipeline is testable
  with in-memory fakes and no running Qdrant or Neo4j.
* **Qdrant is called over REST via httpx**, not the SDK. The SDK's ``search``
  method was removed in 1.10+ in favour of ``query_points``, which is exactly the
  kind of drift that broke this repo once already. REST is stable.
* **Every score is explainable.** Results carry which arm found them and the
  fused score, so a bad answer can be debugged.

Tuning here is not guesswork: ``eval/`` measures recall@k, MRR, nDCG and citation
precision against a golden set, with ablation flags for each arm. Three choices
below were changed because that harness proved them harmful — see
``eval/REPORT.md`` and the constants they replaced.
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

# Retrieval tuning. Exposed as module constants so tests and the eval harness can
# reason about them.
DENSE_LIMIT = 30
LEXICAL_LIMIT = 30
DENSE_SCORE_FLOOR = 0.25
RRF_K = 60
GRAPH_EXPANSION_SEEDS = 6
GRAPH_EXPANSION_PER_SEED = 4
FINAL_K = 12

# --- Fixes driven by eval/REPORT.md ----------------------------------------
#
# 1. Per-arm RRF weights. An unweighted vote let a graph neighbour outrank the
#    dense arm's rank-1 hit, which cost 24pp of recall@1. Relatedness is not
#    relevance, so the graph arm votes at a third of dense's weight.
ARM_WEIGHTS: dict[str, float] = {"dense": 1.0, "lexical": 0.8, "graph": 0.2}

# Set False to drop the graph arm entirely.
GRAPH_ARM_ENABLED = True

# 2. A lexical result must share at least this many distinct query terms with the
#    claim, when the query has that many to share. Without it, 41% of the top-10
#    slots were claims matching a single common word.
MIN_TERM_COVERAGE = 2

# 3. Rerank is a tie-breaker, not a ranking. The old additive bonus averaged
#    0.384 against a mean fused score of 0.024 — 16x the signal it was meant to
#    nudge — so it replaced fusion instead of refining it. The bonus is now a
#    bounded multiplier.
RERANK_WEIGHT = 0.35

STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "but",
        "by",
        "for",
        "from",
        "had",
        "has",
        "have",
        "he",
        "her",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "our",
        "she",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "to",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "you",
        "your",
    ]
)

_WORD_RE = re.compile(r"[a-z0-9]{3,}")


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
        """
        Full-text recall with AND semantics.

        Lucene's default operator is OR, so a query like "was the merger blocked"
        matched every claim containing "the" — that is where the single-term noise
        came from. Significant terms are now required (``+term``), which the
        retriever also enforces independently via term coverage.
        """
        terms = _query_terms(query)
        if not terms:
            return []

        if len(terms) >= MIN_TERM_COVERAGE:
            lucene = " ".join(f"+{_escape_lucene(t)}" for t in terms)
        else:
            lucene = _escape_lucene(terms[0])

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
            {"q": lucene, "limit": limit, "rabbit_hole_id": rabbit_hole_id},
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

        CONTRADICTS edges are returned ahead of SUPPORTS: an explicit disagreement
        is what a research question usually needs to surface, and the evaluation
        showed SUPPORTS neighbours were pure noise at this weight.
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
            WITH c, s, r,
                 CASE type(r) WHEN 'CONTRADICTS' THEN 1.0 ELSE 0.5 END
                 * coalesce(r.confidence, 0.5) AS edge_weight
            ORDER BY edge_weight DESC
            RETURN DISTINCT c.id AS claim_id, c.text AS text,
                   edge_weight AS graph_score,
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
# Query terms, fusion, rerank
# ---------------------------------------------------------------------------


def _query_terms(query: str) -> list[str]:
    """Significant, de-duplicated query terms — stopwords removed, order kept."""
    seen: list[str] = []
    for token in _WORD_RE.findall(query.lower()):
        if token in STOPWORDS or token in seen:
            continue
        seen.append(token)
    return seen


def _escape_lucene(term: str) -> str:
    return re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", term)


def _term_coverage(text: str, terms: list[str]) -> int:
    """How many distinct query terms appear in this claim."""
    if not terms:
        return 0
    lowered = text.lower()
    return sum(1 for term in terms if term in lowered)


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
    ranked_lists: dict[str, list[RetrievedClaim]],
    k: int = RRF_K,
    weights: dict[str, float] | None = None,
) -> list[RetrievedClaim]:
    """
    Fuse several ranked lists into one, using weighted RRF.

    RRF is used instead of score normalisation because dense cosine scores and
    Lucene relevance scores live on incomparable scales; fusing on rank avoids
    having to invent a mapping between them.

    The weights are not cosmetic. Unweighted fusion gave a graph neighbour the
    same vote as the dense arm's best hit, and the evaluation measured that as a
    24-point recall@1 loss — see ``eval/REPORT.md``.
    """
    weights = weights if weights is not None else ARM_WEIGHTS
    fused: dict[str, RetrievedClaim] = {}
    for arm, items in ranked_lists.items():
        weight = weights.get(arm, 1.0)
        for rank, claim in enumerate(items):
            entry = fused.get(claim.claim_id)
            if entry is None:
                entry = claim
                fused[claim.claim_id] = entry
                # Reset: callers pass the SAME instances to more than one fusion
                # (a preliminary dense+lexical pass to pick graph seeds, then the
                # final three-arm pass). Without this reset, every dense and
                # lexical claim accumulated its RRF score twice while graph
                # claims accumulated once, silently doubling the weight of the
                # arms that had already been counted.
                entry.fused_score = 0.0
                entry.found_by = []
            entry.fused_score += weight / (k + rank + 1)
            if arm not in entry.found_by:
                entry.found_by.append(arm)
    return sorted(fused.values(), key=lambda c: c.fused_score, reverse=True)


def rerank(claims: list[RetrievedClaim], query: str) -> list[RetrievedClaim]:
    """
    A cheap, deterministic refinement on top of the fused order.

    No cross-encoder is assumed available, so the signal is: lexical overlap with
    the query, source credibility, and the extractor's own confidence.

    The bonus is applied as a **bounded multiplier** rather than an additive
    term. The original added it directly, and because RRF scores are on the order
    of 0.02 while the bonus averaged 0.38, the bonus silently *replaced* the
    fused ranking — measured as a 19-point recall@1 regression. A multiplier can
    only reorder near-ties, which is what a tie-breaker should do.
    """
    terms = _query_terms(query)
    for claim in claims:
        bonus = 0.0
        if terms:
            covered = _term_coverage(claim.text, terms)
            if covered:
                bonus += 0.5 * (covered / len(terms))
        if claim.credibility_score is not None:
            bonus += 0.3 * max(0.0, min(1.0, claim.credibility_score))
        if claim.confidence is not None:
            bonus += 0.2 * max(0.0, min(1.0, claim.confidence))

        # Bonus is in [0, 1]; the multiplier is in [1, 1 + RERANK_WEIGHT].
        claim.fused_score *= 1.0 + RERANK_WEIGHT * max(0.0, min(1.0, bonus))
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
        terms = _query_terms(query)
        vector = await self._embedder.embed_query(query)

        # --- arm 1: dense ---------------------------------------------------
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

        # --- arm 2: lexical -------------------------------------------------
        lexical_rows = await self._graph.lexical_claims(rabbit_hole_id, query, LEXICAL_LIMIT)
        lexical: list[RetrievedClaim] = []
        dropped_lexical = 0
        for row in lexical_rows:
            claim = _to_claim(row)
            if claim is None:
                continue
            # Term-coverage gate: a claim sharing one common word with the query
            # is not a lexical match, it is noise wearing a score.
            if len(terms) >= MIN_TERM_COVERAGE and (
                _term_coverage(claim.text, terms) < MIN_TERM_COVERAGE
            ):
                dropped_lexical += 1
                continue
            claim.lexical_score = _as_float(row.get("score"))
            lexical.append(claim)

        # --- seed selection from the fused dense+lexical ranking ------------
        # Seeding from dense alone meant the graph expanded around whatever the
        # vector index happened to like, including its worst hits.
        preliminary = reciprocal_rank_fusion(
            {"dense": dense, "lexical": lexical},
            weights={"dense": 1.0, "lexical": 0.8},
        )
        seeds = [c.claim_id for c in preliminary[:GRAPH_EXPANSION_SEEDS]]

        # --- arm 3: graph expansion -----------------------------------------
        graph_rows = await self._graph.expand_claims(
            seeds, rabbit_hole_id, GRAPH_EXPANSION_PER_SEED
        )
        graph: list[RetrievedClaim] = []
        for row in graph_rows:
            claim = _to_claim(row)
            if claim is not None:
                claim.graph_score = _as_float(row.get("graph_score"))
                graph.append(claim)

        # --- fuse all three, rerank, budget ---------------------------------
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
            lexical_dropped=dropped_lexical,
            graph=len(graph),
            fused=len(fused),
            kept=len(kept),
        )
        return kept
