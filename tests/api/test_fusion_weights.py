"""
Fusion weights — ``ARM_WEIGHTS`` is a tuned constant, and nothing tested it.

The audit's finding: reverting ``ARM_WEIGHTS`` to the "catastrophic" unweighted
configuration (every arm at 1.0) left the suite green, even though the report
attributes 24 points of recall@1 to that change. A constant that a regression
can silently undo is not a tuned constant, it is a comment.

These tests pin the weights and assert the *behaviour* the weights exist to
produce: a claim that one weak arm alone found must not outrank a claim that two
strong arms agree on, and — the case an unweighted fusion gets wrong — a
graph-only neighbour must not tie with the dense arm's best hit.
"""

from __future__ import annotations

import pytest

from app.services.retrieval import (
    ARM_WEIGHTS,
    RERANK_WEIGHT,
    RRF_K,
    _to_claim,
    reciprocal_rank_fusion,
    rerank,
)


def claim(cid: str, text: str = "text", **extra):
    parsed = _to_claim(
        {
            "claim_id": cid,
            "text": text,
            "source_id": f"src-{cid}",
            "source_url": f"https://example.invalid/{cid}",
            "source_type": "paper",
            **extra,
        }
    )
    assert parsed is not None
    return parsed


# ---------------------------------------------------------------------------
# The constant itself
# ---------------------------------------------------------------------------


def test_arm_weights_are_pinned():
    """Exact values, not a shape. Changing them is a decision that has to be
    made in this file as well as in the pipeline."""
    assert ARM_WEIGHTS == {"dense": 1.0, "lexical": 0.8, "graph": 0.2}


def test_dense_outweighs_lexical_outweighs_graph():
    assert ARM_WEIGHTS["dense"] > ARM_WEIGHTS["lexical"] > ARM_WEIGHTS["graph"]
    assert ARM_WEIGHTS["graph"] < ARM_WEIGHTS["dense"] / 3


def test_weights_are_not_all_equal():
    """The unweighted configuration is the one the evaluation measured as
    catastrophic; this test exists to fail loudly if it comes back."""
    assert len(set(ARM_WEIGHTS.values())) > 1


# ---------------------------------------------------------------------------
# Behaviour the weights produce
# ---------------------------------------------------------------------------


def test_two_arms_beat_one_arm_at_the_same_rank():
    """A claim found by dense *and* lexical must outrank a claim found by a
    single arm at the same rank. An unweighted fusion of three arms still
    satisfies this, so it is the weakest of the three behavioural tests."""
    both = claim("both")
    dense_only = claim("dense-only")
    graph_only = claim("graph-only")

    fused = reciprocal_rank_fusion(
        {"dense": [dense_only, both], "lexical": [both], "graph": [graph_only]}
    )
    order = [c.claim_id for c in fused]

    assert order.index("both") < order.index("dense-only")
    assert order.index("both") < order.index("graph-only")


def test_graph_only_neighbour_cannot_tie_the_dense_arms_best_hit():
    """Rank 0 in the graph arm versus rank 0 in the dense arm.

    With unweighted fusion these two score identically (1/(k+1) each) and the
    order collapses to whatever the sort happens to do. With the shipped
    weights dense is five times the graph arm, so the dense hit wins outright.
    This is the assertion that reverting ``ARM_WEIGHTS`` breaks.
    """
    dense_best = claim("dense-best")
    graph_best = claim("graph-best")

    fused = reciprocal_rank_fusion({"dense": [dense_best], "graph": [graph_best]})

    assert [c.claim_id for c in fused] == ["dense-best", "graph-best"]
    dense_score = next(c.fused_score for c in fused if c.claim_id == "dense-best")
    graph_score = next(c.fused_score for c in fused if c.claim_id == "graph-best")
    assert dense_score == pytest.approx(ARM_WEIGHTS["dense"] / (RRF_K + 1))
    assert graph_score == pytest.approx(ARM_WEIGHTS["graph"] / (RRF_K + 1))
    assert dense_score > graph_score * 3


def test_graph_neighbour_cannot_outrank_a_two_arm_claim():
    """A graph-only claim at rank 0 versus a dense+lexical claim at rank 4:
    the two-arm claim wins, which is the whole point of down-weighting
    relatedness against relevance."""
    graph_best = claim("graph-best")
    agreed = claim("agreed")
    fillers = [claim(f"d{i}") for i in range(4)]

    fused = reciprocal_rank_fusion(
        {
            "dense": [*fillers, agreed],
            "lexical": [agreed],
            "graph": [graph_best],
        }
    )

    order = [c.claim_id for c in fused]
    assert order.index("agreed") < order.index("graph-best")


def test_fusion_weights_can_be_overridden_without_mutating_the_default():
    """The eval harness and the tests pass explicit weights; that must not
    change the module constant for the next caller."""
    before = dict(ARM_WEIGHTS)
    dense = claim("d")
    graph = claim("g")

    fused = reciprocal_rank_fusion(
        {"dense": [dense], "graph": [graph]}, weights={"dense": 1.0, "graph": 1.0}
    )

    assert fused[0].fused_score == fused[1].fused_score
    assert ARM_WEIGHTS == before


# ---------------------------------------------------------------------------
# The rerank is bounded — a tie-breaker, not a ranking
# ---------------------------------------------------------------------------


def test_rerank_cannot_reorder_more_than_the_documented_multiplier():
    """``RERANK_WEIGHT`` bounds how far the bonus can move a claim: a claim can
    gain at most ``1 + RERANK_WEIGHT`` times its fused score, so a gap larger
    than that cannot be closed by credibility alone."""
    weak_but_credible = claim(
        "weak", "the merger was blocked by regulators", credibility_score=1.0, confidence=1.0
    )
    strong_but_anonymous = claim(
        "strong", "the merger was blocked by regulators", credibility_score=0.0, confidence=0.0
    )
    weak_but_credible.fused_score = 1.0
    strong_but_anonymous.fused_score = 2.0

    rerank([weak_but_credible, strong_but_anonymous], "merger regulators")

    assert weak_but_credible.fused_score <= 1.0 * (1.0 + RERANK_WEIGHT) + 1e-9
    assert strong_but_anonymous.fused_score >= 2.0
    # A 2x gap is wider than the multiplier can bridge, so order is preserved.
    assert strong_but_anonymous.fused_score > weak_but_credible.fused_score


def test_rerank_multiplier_never_exceeds_its_bound():
    claim_ = claim("a", "merger regulators", credibility_score=5.0, confidence=5.0)
    claim_.fused_score = 0.01

    rerank([claim_], "merger regulators")

    assert claim_.fused_score <= 0.01 * (1.0 + RERANK_WEIGHT) + 1e-9
