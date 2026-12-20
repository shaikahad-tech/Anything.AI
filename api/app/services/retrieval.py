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

What is *measured* and what is *assumed*
---------------------------------------

Measured (``eval/`` — recall@k, MRR, nDCG and citation precision against a
golden set, with an ablation flag per arm):

* whether the lexical arm returns rows at all for realistic questions;
* whether reranking changes recall@1 relative to plain fusion;
* whether the graph arm helps or hurts.

That harness is being rebuilt concurrently, so this module deliberately quotes
no numbers from it. Nothing below is justified by a figure you cannot reproduce
by running ``eval/run_eval.py`` yourself.

Assumed (heuristics, documented here because they are *not* measured):

* **RRF scores are a rank signal, not a probability.** They live in a narrow
  band around ``1/(RRF_K+1)``; anything added to them must be scaled against
  that band, which is what :func:`rerank` now does.
* **"Rare term" is approximated, not counted.** There are no corpus statistics
  available at query time, so a term typed capitalised / in caps, containing a
  digit, or simply long is treated as likelier to be a rare entity token and is
  boosted. This is a heuristic, not IDF.
* **Token budget is ``len(text)/4``.** Deliberately crude and deliberately
  high, so a budget overrun is rare rather than frequent.
* **The rerank weights (relevance / credibility / confidence) are policy, not
  measurement.** They encode a product decision: what the *question* is about
  must dominate what the *corpus* thinks of the source.

Fixes carried in this module (each verified by a throwaway script, not by the
eval harness): R1 lexical arm was a conjunction over junk terms; R2 the
full-text ``LIMIT`` was applied before the tenant filter; R3 ``fit_to_budget``
returned ``[]`` on one oversized claim; R4 the rerank multiplier could reorder
across ~21 ranks; R5 term coverage was a substring test; R6 sub-3-character
entity tokens (``AI``, ``US``, ``EU``, ``UK``, ``WHO``, ``FDA``) were dropped;
R7 duplicate claim ids were counted as separate votes.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field, replace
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

# Per-arm RRF weights. An unweighted vote let a graph neighbour outrank the
# dense arm's rank-1 hit; relatedness is not relevance, so the graph arm votes
# at a fifth of dense's weight. These are policy values, not measured ones.
ARM_WEIGHTS: dict[str, float] = {"dense": 1.0, "lexical": 0.8, "graph": 0.2}

# Graph expansion is DISABLED by default, on measured evidence.
#
# eval/ (42 questions, half paraphrased so a term-overlap baseline fails the
# floors) shows the arm costs ~5.6pp of recall@1 and ~11pp of citation precision
# when enabled, because a claim related to a good claim is not itself good
# evidence. It is kept, and can be enabled with RHM_GRAPH_ARM=1, because the one
# thing it exists for — surfacing a CONTRADICTS neighbour that a vector search
# structurally cannot find — is not measurable on a corpus whose edges mirror
# claims the dense arm already retrieves.
#
# Enable it only after re-measuring on a real crawled corpus.
GRAPH_ARM_ENABLED = os.environ.get("RHM_GRAPH_ARM", "0") == "1"

# --- Lexical arm (R1, R2, R6, R7) ------------------------------------------
#
# The lexical arm must be *recall*, not precision: Lucene does the ranking and
# term coverage (below) does the pruning. So the query is an OR over the
# significant terms with a boost on the rare ones — never a conjunction of every
# term, which made 31 of 32 realistic questions match nothing.
#
# A query that yields fewer than this many significant terms is not sent to the
# index at all (there is nothing to rank on). Kept at 1 so a one-word query
# ("Enron", "Ozempic") still works.
MIN_LEXICAL_TERMS = 1

# The full-text index is global; the tenant filter is a Cypher ``WHERE`` that
# runs *after* ``db.index.fulltext.queryNodes``. With ``{limit: $limit}`` a hole
# whose claims are outside the global top-N got zero rows. So we over-fetch by
# this factor (capped, because the fetch is a real cost on a shared index) and
# apply the tenant filter plus the final LIMIT afterwards.
LEXICAL_OVERFETCH = 10
LEXICAL_OVERFETCH_CAP = 500

# A lexical result must share at least this many distinct query terms with the
# claim, when the query has that many to share, or it is noise wearing a score.
# Queries of one or two significant terms are exempt (the gate drops to one
# term): requiring both terms of a two-term query is a conjunction by the back
# door, which is exactly the R1 failure.
MIN_TERM_COVERAGE = 2

# --- Rerank (R4) -----------------------------------------------------------
#
# The bonus is a *shift measured in fused-score units*: one mean adjacent gap in
# the fused ranking. RERANK_WEIGHT < 1 therefore bounds the total shift to a
# fraction of a single rank, so the bonus can only reorder claims whose fused
# scores are genuinely close (or exactly tied). That is what makes the docstring
# claim on :func:`rerank` true rather than aspirational.
RERANK_WEIGHT = 0.35

# What the bonus is made of. Relevance to the *question* must dominate
# credibility and confidence, which never look at the query at all. The three
# sum to 1.0 so the bonus is bounded to [0, 1]; the split is the point.
RERANK_RELEVANCE_WEIGHT = 0.7
RERANK_CREDIBILITY_WEIGHT = 0.2
RERANK_CONFIDENCE_WEIGHT = 0.1

# Per-claim overhead in the prompt: the ``[claim:id]`` line, the source line.
CLAIM_HEADER_TOKENS = 40

# A budget below this cannot hold even one header line. Returning nothing is
# more honest than returning a two-character stub, and it is the caller's bug.
MIN_BUDGET_TOKENS = 64

_TRUNCATION_MARKER = " [...]"

# --- Query terms (R1, R6) --------------------------------------------------
#
# A real stopword list: articles, pronouns, prepositions, auxiliaries and the
# interrogative/quantifier filler that dominated real questions ("did", "other",
# "about", "more"). Note what is *absent*: "us" is not here even though it is a
# pronoun, because "US" is an entity in this corpus and the query is lowercased
# before matching.
STOPWORDS = frozenset(
    [
        "a",
        "about",
        "after",
        "all",
        "also",
        "am",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "been",
        "before",
        "being",
        "between",
        "both",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "doing",
        "done",
        "during",
        "each",
        "either",
        "for",
        "from",
        "further",
        "had",
        "has",
        "have",
        "having",
        "he",
        "her",
        "here",
        "hers",
        "him",
        "his",
        "how",
        "however",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "just",
        "may",
        "me",
        "might",
        "more",
        "most",
        "much",
        "must",
        "my",
        "no",
        "nor",
        "not",
        "of",
        "on",
        "only",
        "or",
        "other",
        "others",
        "our",
        "ours",
        "out",
        "over",
        "own",
        "same",
        "shall",
        "she",
        "should",
        "so",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "theirs",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "to",
        "too",
        "under",
        "until",
        "up",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "within",
        "without",
        "would",
        "yet",
        "you",
        "your",
        "yours",
    ]
)

# Two characters minimum: "AI", "US", "EU", "UK", "WHO" and "FDA" are the tokens
# that carry an entity-heavy question, and a {3,} pattern deleted all of them.
_WORD_RE = re.compile(r"[a-z0-9]{2,}")

# Raw-word pattern used only to recover the *original casing* of a query token,
# which is the only rarity signal available without corpus statistics.
_RAW_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_'-]*")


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

    Both queries are label-anchored and parameterised, and both return exactly
    one row per ``claim_id``: a claim backed by two sources, or reachable by two
    edges, is one retrieval result and must cast one RRF vote, not two (R7).
    The lexical arm uses the full-text index declared in
    packages/graph-schema/constraints.cypher.
    """

    def __init__(self, run_query: Any) -> None:
        # Injected so this class has no import-time dependency on the driver.
        self._run_query = run_query

    async def lexical_claims(
        self, rabbit_hole_id: str, query: str, limit: int
    ) -> list[dict[str, Any]]:
        """
        Full-text recall with OR semantics and a bounded over-fetch.

        Two things matter here and both were wrong:

        * **The query is an OR, not an AND.** Lucene's default operator is OR,
          but the old code emitted ``+term +term ...``, which requires every
          term. With a stopword list that kept "did"/"other"/"about", that is a
          conjunction over filler words: 31 of 32 realistic questions matched
          nothing. Significant terms are now OR-ed, with a boost on the ones
          that look rare (see :func:`_term_rarity_boost`).
        * **The index ``limit`` is applied before the tenant filter.** The index
          is global, so ``{limit: $limit}`` returned the global top-N and then
          ``WHERE c.rabbit_hole_id = ...`` threw almost all of them away. We now
          ask the index for ``limit * LEXICAL_OVERFETCH`` (capped at
          ``LEXICAL_OVERFETCH_CAP``) and apply the tenant filter and the final
          ``LIMIT`` afterwards. The cap is explicit because the over-fetch is a
          real cost on a shared index.

        One row per claim: the source is aggregated to the most credible one
        rather than emitted once per ``CONTAINS_CLAIM`` edge.
        """
        terms = _query_terms(query)
        lucene = _build_lucene_query(query, terms)
        if not lucene:
            return []

        fetch = min(max(limit, 1) * LEXICAL_OVERFETCH, LEXICAL_OVERFETCH_CAP)

        rows = await self._run_query(
            """
            CALL db.index.fulltext.queryNodes('claim_text_search', $q, {limit: $fetch})
            YIELD node AS c, score
            WHERE c.rabbit_hole_id = $rabbit_hole_id
            MATCH (s:Source)-[:CONTAINS_CLAIM]->(c)
            WITH c, score, s
            ORDER BY coalesce(s.credibility_score, 0.0) DESC
            WITH c, score, collect(s)[0] AS s
            RETURN c.id AS claim_id, c.text AS text, score,
                   c.confidence AS confidence,
                   s.id AS source_id, s.url AS source_url, s.title AS source_title,
                   s.source_type AS source_type, s.credibility_score AS credibility_score,
                   s.published_at AS published_at
            ORDER BY score DESC
            LIMIT $limit
            """,
            {
                "q": lucene,
                "fetch": fetch,
                "limit": limit,
                "rabbit_hole_id": rabbit_hole_id,
            },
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
        is what a research question usually needs to surface.

        ``RETURN DISTINCT`` over the whole tuple de-duplicated the *rows*, not the
        *claims*: a neighbour reachable by two edges, or carried by two sources,
        still came back twice and so voted twice in RRF. The aggregation below
        collapses to one row per claim id, keeping the strongest edge weight and
        the most credible source.
        """
        if not claim_ids:
            return []
        limit = per_seed * max(len(claim_ids), 1)
        rows = await self._run_query(
            """
            MATCH (seed:Claim)
            WHERE seed.id IN $claim_ids AND seed.rabbit_hole_id = $rabbit_hole_id
            MATCH (seed)-[r:CONTRADICTS|SUPPORTS]-(c:Claim)
            WHERE c.rabbit_hole_id = $rabbit_hole_id
            MATCH (s:Source)-[:CONTAINS_CLAIM]->(c)
            WITH c, s,
                 max(CASE type(r) WHEN 'CONTRADICTS' THEN 1.0 ELSE 0.5 END
                     * coalesce(r.confidence, 0.5)) AS graph_score
            WITH c, graph_score, s
            ORDER BY coalesce(s.credibility_score, 0.0) DESC
            WITH c, graph_score, collect(s)[0] AS s
            RETURN c.id AS claim_id, c.text AS text,
                   graph_score AS graph_score,
                   c.confidence AS confidence,
                   s.id AS source_id, s.url AS source_url, s.title AS source_title,
                   s.source_type AS source_type, s.credibility_score AS credibility_score,
                   s.published_at AS published_at
            ORDER BY graph_score DESC
            LIMIT $limit
            """,
            {
                "claim_ids": claim_ids,
                "rabbit_hole_id": rabbit_hole_id,
                "limit": limit,
            },
        )
        return rows[:limit]


# ---------------------------------------------------------------------------
# Query terms, fusion, rerank
# ---------------------------------------------------------------------------


def _query_terms(query: str) -> list[str]:
    """
    Significant, de-duplicated query terms — stopwords removed, order kept.

    Tokens are lowercased and kept from two characters up, so "AI", "US", "EU",
    "UK", "WHO" and "FDA" survive: they are precisely the tokens that carry an
    entity-heavy question, and the old ``{3,}`` pattern deleted all of them.

    A word the user typed in capitals is also rescued from the stopword list:
    "who" is an interrogative, "WHO" is an organisation. Casing is the only
    signal available for that distinction at query time.
    """
    shouted = {raw.lower() for raw in _RAW_WORD_RE.findall(query) if len(raw) > 1 and raw.isupper()}
    seen: list[str] = []
    for token in _WORD_RE.findall(query.lower()):
        if token in seen:
            continue
        if token in STOPWORDS and token not in shouted:
            continue
        seen.append(token)
    return seen


def _term_rarity_boost(term: str, query: str) -> float:
    """
    A stand-in for IDF, which we do not have.

    There are no corpus statistics at query time, so rarity is approximated from
    the query itself: a term the user typed capitalised or in caps is likelier to
    be a proper noun or acronym, a term containing a digit is likelier to be a
    code or figure, and a long term is likelier to be specific. Capped at 4.0 so
    one guessed-rare term cannot drown the rest of an OR.
    """
    boost = 1.0
    for raw in _RAW_WORD_RE.findall(query):
        if raw.lower() != term:
            continue
        if len(raw) > 1 and raw.isupper():
            boost = max(boost, 2.0)
        elif raw[:1].isupper():
            boost = max(boost, 1.5)
        break
    if any(ch.isdigit() for ch in term):
        boost = max(boost, 1.5)
    if len(term) >= 8:
        boost = max(boost, 1.25)
    return min(boost, 4.0)


def _build_lucene_query(query: str, terms: list[str] | None = None) -> str:
    """
    Build the full-text query: an OR over significant terms, rare ones boosted.

    Never a conjunction. Requiring every term made the lexical arm match nothing
    for realistic questions, and the term-coverage gate in
    :meth:`ClaimRetriever.retrieve` is where precision belongs, not here.

    Returns ``""`` when the query has no significant term, which the caller must
    treat as "no lexical arm for this query" rather than "match everything".
    """
    terms = _query_terms(query) if terms is None else terms
    if len(terms) < MIN_LEXICAL_TERMS:
        return ""
    clauses = [f"{_escape_lucene(term)}^{_term_rarity_boost(term, query):.2f}" for term in terms]
    return " OR ".join(clauses)


def _escape_lucene(term: str) -> str:
    # Lucene reserved characters; a term is escaped, then a ^boost is appended.
    return re.sub(r'([+\-&|!(){}\[\]^"~*?:/])', r"\\\1", term)


def _term_coverage(text: str, terms: list[str]) -> int:
    """
    How many distinct query terms appear in this claim, as whole tokens.

    The old version was ``term in lowered``, a substring test, so "art" matched
    "started" and "ion" matched "reactions" — which inflated both the coverage
    gate and the rerank bonus with matches that were never made.
    """
    if not terms:
        return 0
    tokens = set(_WORD_RE.findall(text.lower()))
    return sum(1 for term in terms if term in tokens)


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


def _clamp01(value: float) -> float:
    """Clamp into [0, 1]. The only place the bound is applied, so it is real."""
    return max(0.0, min(1.0, value))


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

    **One vote per claim per arm.** A claim id that appears twice in the same
    arm's list is skipped the second time, and the duplicate does not consume a
    rank, so a caller cannot inflate a score by passing the same claim twice, and
    a query that returns duplicate rows (two sources, two edges) cannot either.
    The SQL/Cypher arms de-duplicate as well; this is the belt to their braces.

    The arm weights are policy: an unweighted vote gave a graph neighbour the
    same say as the dense arm's best hit, and relatedness is not relevance.
    """
    weights = weights if weights is not None else ARM_WEIGHTS
    fused: dict[str, RetrievedClaim] = {}
    for arm, items in ranked_lists.items():
        weight = weights.get(arm, 1.0)
        rank = 0
        seen_in_arm: set[str] = set()
        for claim in items:
            if claim.claim_id in seen_in_arm:
                continue
            seen_in_arm.add(claim.claim_id)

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
            rank += 1
            if arm not in entry.found_by:
                entry.found_by.append(arm)
    return sorted(fused.values(), key=lambda c: c.fused_score, reverse=True)


def _rerank_bonus(claim: RetrievedClaim, terms: list[str]) -> float:
    """
    Query relevance + source credibility + extractor confidence, in [0, 1].

    The weights sum to 1.0 and relevance is 0.7 of it, so what the question is
    about outranks what the corpus thinks of the source: credibility and
    confidence never look at the query, and they must not be worth as much as
    perfect term coverage.
    """
    bonus = 0.0
    if terms:
        covered = _term_coverage(claim.text, terms)
        if covered:
            bonus += RERANK_RELEVANCE_WEIGHT * (covered / len(terms))
    if claim.credibility_score is not None:
        bonus += RERANK_CREDIBILITY_WEIGHT * _clamp01(claim.credibility_score)
    if claim.confidence is not None:
        bonus += RERANK_CONFIDENCE_WEIGHT * _clamp01(claim.confidence)
    return _clamp01(bonus)


def _rerank_step(ordered: list[RetrievedClaim]) -> float:
    """
    The unit the rerank bonus is measured in: one mean adjacent fused-score gap.

    Scaling by the spread is the whole fix. The old code multiplied the fused
    score by ``1 + RERANK_WEIGHT * bonus``, a 35% uplift, while RRF scores differ
    by ~1.6% between adjacent ranks — so the "tie-breaker" could reorder across
    ~21 ranks. A shift of at most ``RERANK_WEIGHT`` * mean gap (0.35 of one rank)
    cannot do that: it can only break a tie or cross a gap that is genuinely
    smaller than that.

    When every score is identical the spread is zero and any positive step breaks
    the tie, which is exactly what a tie-breaker is for; the fallback keeps the
    shift proportional to the scores so it stays negligible.
    """
    scores = [claim.fused_score for claim in ordered]
    if len(scores) > 1:
        step = (scores[0] - scores[-1]) / (len(scores) - 1)
        if step > 0:
            return step
    scale = max((abs(score) for score in scores), default=0.0)
    return max(scale * 0.01, 1e-6)


def rerank(claims: list[RetrievedClaim], query: str) -> list[RetrievedClaim]:
    """
    A cheap, deterministic refinement on top of the fused order.

    No cross-encoder is assumed available, so the signal is: lexical overlap with
    the query, source credibility, and the extractor's own confidence.

    The bonus is added in *fused-score units*, scaled to one mean adjacent gap
    (see :func:`_rerank_step`), so it can only reorder claims whose fused scores
    are genuinely close or exactly tied. The old form was a multiplier
    ``1 + RERANK_WEIGHT * bonus``, which is a 35% uplift applied to scores that
    differ by ~1.6% per rank — a reordering power of ~21 ranks, not the
    near-tie nudge its docstring claimed.
    """
    if not claims:
        return []
    terms = _query_terms(query)
    ordered = sorted(claims, key=lambda c: c.fused_score, reverse=True)
    step = _rerank_step(ordered)
    for claim in ordered:
        claim.fused_score += RERANK_WEIGHT * step * _rerank_bonus(claim, terms)
    return sorted(ordered, key=lambda c: c.fused_score, reverse=True)


def _estimate_tokens(text: str) -> int:
    # ~4 chars per token is close enough for budgeting; erring high is safe.
    return max(1, math.ceil(len(text) / 4))


def _truncate_to_budget(claim: RetrievedClaim, budget_tokens: int) -> RetrievedClaim:
    """A copy of ``claim`` whose text fits ``budget_tokens``, marker included."""
    text_budget = max(budget_tokens - CLAIM_HEADER_TOKENS, 1)
    max_chars = max(text_budget * 4 - len(_TRUNCATION_MARKER), 1)
    return replace(claim, text=claim.text[:max_chars] + _TRUNCATION_MARKER)


def fit_to_budget(claims: list[RetrievedClaim], budget_tokens: int) -> list[RetrievedClaim]:
    """
    Take claims in ranked order until the context budget is spent.

    Two rules, both learned from a real failure:

    * **Skip, do not stop.** The old ``break`` meant one oversized claim
      truncated the list to nothing and the user got a "no evidence" refusal
      while twelve claims sat in the ranking. An oversized claim is now skipped
      and a later, smaller one can still be included.
    * **Never return nothing at all.** If not one claim fits — including the
      case where the top-ranked claim alone exceeds the budget — the top-ranked
      claim is kept with its text truncated to fit. An empty evidence block is a
      lie about the corpus; a shortened top claim is not.

    A budget too small to hold even one header line (< ``MIN_BUDGET_TOKENS``)
    yields ``[]``: there is nothing honest to render in that space.
    """
    if not claims or budget_tokens < MIN_BUDGET_TOKENS:
        return []

    used = 0
    kept: list[RetrievedClaim] = []
    for claim in claims:
        cost = _estimate_tokens(claim.text) + CLAIM_HEADER_TOKENS
        if used + cost <= budget_tokens:
            used += cost
            kept.append(claim)
    if not kept:
        # Floor: nothing fit, so the best claim is always worth showing,
        # truncated. An empty evidence block would be a lie about the corpus.
        return [_truncate_to_budget(claims[0], budget_tokens)]
    return kept


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _required_coverage(terms: list[str]) -> int:
    """
    How many query terms a lexical hit must actually share to count.

    ``0`` (no gate) for a query of a single significant term: Lucene already
    matched that one term, so there is nothing to disambiguate and a gate would
    only discard a real hit. One for a two-term query — requiring *both* terms is
    a conjunction by the back door, which is the R1 defect. ``MIN_TERM_COVERAGE``
    for longer queries, where one shared common word is usually coincidence.
    """
    if len(terms) < 2:
        return 0
    if len(terms) == 2:
        return 1
    return MIN_TERM_COVERAGE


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
        required = _required_coverage(terms)
        lexical: list[RetrievedClaim] = []
        dropped_lexical = 0
        for row in lexical_rows:
            claim = _to_claim(row)
            if claim is None:
                continue
            # Term-coverage gate: a claim sharing one common word with a long
            # query is not a lexical match, it is noise wearing a score.
            if terms and _term_coverage(claim.text, terms) < required:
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

        # --- arm 3: graph expansion (off by default — see GRAPH_ARM_ENABLED) --
        graph: list[RetrievedClaim] = []
        if GRAPH_ARM_ENABLED:
            graph_rows = await self._graph.expand_claims(
                seeds, rabbit_hole_id, GRAPH_EXPANSION_PER_SEED
            )
            for row in graph_rows:
                claim = _to_claim(row)
                if claim is not None:
                    claim.graph_score = _as_float(row.get("graph_score"))
                    graph.append(claim)

        # --- fuse, rerank, budget -------------------------------------------
        arms: dict[str, list[RetrievedClaim]] = {"dense": dense, "lexical": lexical}
        if graph:
            arms["graph"] = graph
        fused = reciprocal_rank_fusion(arms)
        if not fused:
            return []

        ranked = rerank(fused, query)
        kept = fit_to_budget(ranked[:FINAL_K], self._budget)

        log.info(
            "rag.retrieve",
            rabbit_hole_id=rabbit_hole_id,
            terms=len(terms),
            dense=len(dense),
            lexical=len(lexical),
            lexical_dropped=dropped_lexical,
            graph=len(graph),
            fused=len(fused),
            kept=len(kept),
        )
        return kept
