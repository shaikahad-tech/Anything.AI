"""
Retrieval tests — the hybrid pipeline, fusion, reranking and budgeting.

These run against in-memory fakes, so they assert retrieval *behaviour* without
needing Qdrant or Neo4j. Each test names the defect it protects against.
"""

from __future__ import annotations

from app.services.retrieval import (
    DENSE_SCORE_FLOOR,
    ClaimRetriever,
    _estimate_tokens,
    _to_claim,
    fit_to_budget,
    reciprocal_rank_fusion,
    rerank,
)

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeEmbedder:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def embed_query(self, text: str) -> list[float]:
        self.calls.append(text)
        return [0.1, 0.2, 0.3]

    async def embed_one(self, text: str) -> list[float]:  # pragma: no cover - compat
        return await self.embed_query(text)


class FakeVectorStore:
    def __init__(self, rows: list[tuple[dict, float]]) -> None:
        self._rows = rows
        self.kwargs: dict = {}

    async def search(self, vector, *, rabbit_hole_id, limit, score_threshold=None):
        self.kwargs = {
            "rabbit_hole_id": rabbit_hole_id,
            "limit": limit,
            "score_threshold": score_threshold,
        }
        return self._rows


class FakeGraphStore:
    def __init__(self, lexical: list[dict] | None = None, graph: list[dict] | None = None) -> None:
        self._lexical = lexical or []
        self._graph = graph or []
        self.expand_args: dict = {}

    async def lexical_claims(self, rabbit_hole_id, query, limit):
        return self._lexical

    async def expand_claims(self, claim_ids, rabbit_hole_id, per_seed):
        self.expand_args = {"claim_ids": claim_ids, "per_seed": per_seed}
        return self._graph


def payload(cid: str, text: str, sid: str = "s1", **extra) -> dict:
    base = {
        "claim_id": cid,
        "text": text,
        "source_id": sid,
        "source_url": f"https://example.com/{sid}",
        "source_type": "article",
    }
    base.update(extra)
    return base


# ---------------------------------------------------------------------------
# Fusion
# ---------------------------------------------------------------------------


def test_rrf_fuses_and_records_every_arm():
    a = _to_claim(payload("a", "alpha"))
    b = _to_claim(payload("b", "beta"))
    c = _to_claim(payload("c", "gamma"))

    fused = reciprocal_rank_fusion(
        {"dense": [a, b], "lexical": [b, c], "graph": [c]}
    )
    by_id = {x.claim_id: x for x in fused}

    # 'b' appears in two arms, so it must outrank items seen once.
    assert fused[0].claim_id == "b"
    assert set(by_id["b"].found_by) == {"dense", "lexical"}
    assert by_id["c"].found_by == ["lexical", "graph"]
    assert by_id["a"].found_by == ["dense"]


def test_rrf_deduplicates_the_same_claim_across_arms():
    a1 = _to_claim(payload("a", "alpha"))
    a2 = _to_claim(payload("a", "alpha again"))
    fused = reciprocal_rank_fusion({"dense": [a1], "lexical": [a2]})
    assert len(fused) == 1
    assert fused[0].fused_score > 0


def test_rrf_handles_empty_input():
    assert reciprocal_rank_fusion({"dense": [], "lexical": []}) == []


# ---------------------------------------------------------------------------
# Rerank
# ---------------------------------------------------------------------------


def test_rerank_promotes_lexical_overlap():
    on_topic = _to_claim(payload("a", "the merger was blocked by regulators"))
    off_topic = _to_claim(payload("b", "a recipe for sourdough bread"))
    on_topic.fused_score = off_topic.fused_score = 0.1

    ranked = rerank([off_topic, on_topic], "merger regulators")
    assert ranked[0].claim_id == "a"


def test_rerank_uses_credibility_and_confidence():
    low = _to_claim(payload("a", "same text", credibility_score=0.1, confidence=0.1))
    high = _to_claim(payload("b", "same text", credibility_score=0.9, confidence=0.9))
    low.fused_score = high.fused_score = 0.1

    ranked = rerank([low, high], "text")
    assert ranked[0].claim_id == "b"


def test_rerank_survives_missing_scores():
    bare = _to_claim(payload("a", "text"))
    assert bare.credibility_score is None
    ranked = rerank([bare], "text")
    assert ranked[0].claim_id == "a"


# ---------------------------------------------------------------------------
# Budget
# ---------------------------------------------------------------------------


def test_fit_to_budget_drops_overflow_and_keeps_order():
    claims = []
    for i in range(20):
        c = _to_claim(payload(f"c{i}", "x" * 400))
        c.fused_score = 1.0 - i / 100
        claims.append(c)

    kept = fit_to_budget(claims, budget_tokens=300)
    assert 0 < len(kept) < 20
    assert kept == claims[: len(kept)]
    total = sum(_estimate_tokens(c.text) + 40 for c in kept)
    assert total <= 300


def test_fit_to_budget_keeps_at_least_nothing_when_too_small():
    claims = [_to_claim(payload("a", "x" * 4000))]
    assert fit_to_budget(claims, budget_tokens=10) == []


# ---------------------------------------------------------------------------
# End-to-end hybrid retrieval
# ---------------------------------------------------------------------------


async def test_retrieve_combines_all_three_arms(rh_id):
    vectors = FakeVectorStore([(payload("d1", "dense hit"), 0.9)])
    graph = FakeGraphStore(
        lexical=[{**payload("l1", "lexical hit"), "score": 3.2}],
        graph=[{**payload("g1", "graph neighbour"), "graph_score": 0.8}],
    )
    retriever = ClaimRetriever(vectors, graph, FakeEmbedder())

    results = await retriever.retrieve(rh_id, "what happened")

    ids = {c.claim_id for c in results}
    assert ids == {"d1", "l1", "g1"}
    for claim in results:
        assert claim.found_by, "every result must record which arm found it"


async def test_retrieve_applies_score_floor_and_tenant_filter(rh_id):
    store = FakeVectorStore([])
    retriever = ClaimRetriever(store, FakeGraphStore(), FakeEmbedder())

    await retriever.retrieve(rh_id, "query")

    # Without a threshold, an unrelated query still returns TOP_K noise, which is
    # how the original implementation manufactured confident wrong answers.
    assert store.kwargs["score_threshold"] == DENSE_SCORE_FLOOR
    assert store.kwargs["rabbit_hole_id"] == rh_id


async def test_retrieve_seeds_graph_expansion_from_dense_hits_only(rh_id):
    vectors = FakeVectorStore([(payload("d1", "one"), 0.9), (payload("d2", "two"), 0.8)])
    graph = FakeGraphStore()
    retriever = ClaimRetriever(vectors, graph, FakeEmbedder())

    await retriever.retrieve(rh_id, "q")
    assert graph.expand_args["claim_ids"] == ["d1", "d2"]


async def test_retrieve_returns_empty_when_nothing_matches(rh_id):
    retriever = ClaimRetriever(FakeVectorStore([]), FakeGraphStore(), FakeEmbedder())
    assert await retriever.retrieve(rh_id, "q") == []


async def test_retrieve_uses_query_space_embedding(rh_id):
    embedder = FakeEmbedder()
    retriever = ClaimRetriever(FakeVectorStore([]), FakeGraphStore(), embedder)
    await retriever.retrieve(rh_id, "asymmetric query")
    assert embedder.calls == ["asymmetric query"]


def test_to_claim_rejects_payload_without_id():
    assert _to_claim({"text": "no id"}) is None


def test_to_claim_tolerates_bad_numeric_fields():
    claim = _to_claim(payload("a", "t", credibility_score="not-a-number"))
    assert claim is not None
    assert claim.credibility_score is None


def test_retrieved_claim_round_trips_to_payload():
    claim = _to_claim(payload("a", "text", credibility_score=0.7))
    assert claim is not None
    assert claim.to_payload()["claim_id"] == "a"
