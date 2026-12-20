"""
Unit tests for the pure metric functions.

Run with:  python -m pytest eval/tests -q
(Also importable with plain ``python -m unittest`` — see ``eval/tests/__init__.py``.)
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

EVAL_DIR = Path(__file__).resolve().parents[1]
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

import metrics

# ---------------------------------------------------------------------------
# recall@k
# ---------------------------------------------------------------------------


def test_recall_at_k_full_and_partial() -> None:
    retrieved = ["a", "b", "c", "d"]
    relevant = ["b", "d"]
    assert metrics.recall_at_k(retrieved, relevant, 1) == 0.0
    assert metrics.recall_at_k(retrieved, relevant, 2) == 0.5
    assert metrics.recall_at_k(retrieved, relevant, 4) == 1.0


def test_recall_at_k_ignores_rank_within_k() -> None:
    # A hit at rank 1 and a hit at rank 5 are worth the same to recall.
    assert metrics.recall_at_k(["x", "y", "z"], ["z"], 3) == 1.0


def test_recall_at_k_is_monotonic_in_k() -> None:
    retrieved = ["a", "b", "c", "d", "e"]
    relevant = ["b", "e"]
    values = [metrics.recall_at_k(retrieved, relevant, k) for k in range(1, 6)]
    assert values == sorted(values)


def test_recall_at_k_duplicates_do_not_inflate() -> None:
    assert metrics.recall_at_k(["a", "a", "a"], ["a"], 3) == 1.0


def test_recall_at_k_rejects_empty_relevant() -> None:
    with pytest.raises(ValueError):
        metrics.recall_at_k(["a"], [], 3)


def test_recall_at_k_rejects_bad_k() -> None:
    with pytest.raises(ValueError):
        metrics.recall_at_k(["a"], ["a"], 0)


def test_recall_at_ks_returns_every_cutoff() -> None:
    got = metrics.recall_at_ks(["a", "b", "c"], ["c"], (1, 3))
    assert got == {1: 0.0, 3: 1.0}


# ---------------------------------------------------------------------------
# MRR
# ---------------------------------------------------------------------------


def test_mrr_reciprocal_rank() -> None:
    assert metrics.mean_reciprocal_rank(["a", "b"], ["a"]) == 1.0
    assert metrics.mean_reciprocal_rank(["a", "b"], ["b"]) == 0.5
    assert metrics.mean_reciprocal_rank(["a", "b", "c"], ["c"]) == pytest.approx(1 / 3)


def test_mrr_zero_when_nothing_relevant() -> None:
    assert metrics.mean_reciprocal_rank(["a", "b"], ["z"]) == 0.0


def test_mrr_uses_first_hit_only() -> None:
    # Two relevant claims retrieved, best at rank 2: MRR is 1/2, not 1/2 + 1/3.
    assert metrics.mean_reciprocal_rank(["a", "b", "c"], ["b", "c"]) == 0.5


# ---------------------------------------------------------------------------
# nDCG@k
# ---------------------------------------------------------------------------


def test_ndcg_perfect_ranking_is_one() -> None:
    assert metrics.ndcg_at_k(["a", "b", "c"], ["a", "b"], 10) == pytest.approx(1.0)


def test_ndcg_empty_ranking_is_zero() -> None:
    assert metrics.ndcg_at_k([], ["a"], 10) == 0.0


def test_ndcg_penalises_late_hits() -> None:
    relevant = ["a"]
    early = metrics.ndcg_at_k(["a", "x", "y"], relevant, 10)
    late = metrics.ndcg_at_k(["x", "y", "a"], relevant, 10)
    assert early == pytest.approx(1.0)
    assert late < early
    assert late == pytest.approx(1 / math.log2(4))


def test_ndcg_matches_hand_computation() -> None:
    # relevant = {a, c}; retrieved = [a, b, c]
    # dcg  = 1/log2(2) + 0 + 1/log2(4) = 1.5
    # idcg = 1/log2(2) + 1/log2(3)
    expected = (1.0 + 1 / math.log2(4)) / (1.0 + 1 / math.log2(3))
    assert metrics.ndcg_at_k(["a", "b", "c"], ["a", "c"], 10) == pytest.approx(expected)


def test_ndcg_graded_gains() -> None:
    relevant = ["a", "b"]
    gains = {"a": 1.0, "b": 0.5}
    # Putting the high-gain claim first must beat putting it second.
    good = metrics.ndcg_at_k(["a", "b"], relevant, 10, gains)
    bad = metrics.ndcg_at_k(["b", "a"], relevant, 10, gains)
    assert good > bad
    assert good == pytest.approx(1.0)


def test_ndcg_truncates_at_k() -> None:
    assert metrics.ndcg_at_k(["x", "y", "a"], ["a"], 2) == 0.0


# ---------------------------------------------------------------------------
# citation precision / recall / groundedness
# ---------------------------------------------------------------------------


def test_citation_precision() -> None:
    assert metrics.citation_precision(["a", "b"], ["a", "b"]) == 1.0
    assert metrics.citation_precision(["a", "z"], ["a"]) == 0.5
    assert metrics.citation_precision(["z"], ["a"]) == 0.0


def test_citation_precision_zero_when_nothing_cited() -> None:
    assert metrics.citation_precision([], ["a"]) == 0.0


def test_citation_recall() -> None:
    assert metrics.citation_recall(["a"], ["a", "b"]) == 0.5
    assert metrics.citation_recall([], ["a"]) == 0.0
    assert metrics.citation_recall(["a", "b"], ["a", "b"]) == 1.0


def test_citation_recall_ignores_invented_ids() -> None:
    # An invented ID must not count towards recall.
    assert metrics.citation_recall(["z"], ["a"]) == 0.0


def test_groundedness() -> None:
    assert metrics.groundedness(["a", "b"], ["a", "b", "c"]) == 1.0
    assert metrics.groundedness(["a", "z"], ["a", "b"]) == 0.5
    assert metrics.groundedness(["z"], ["a"]) == 0.0


def test_groundedness_zero_when_nothing_cited() -> None:
    # Documented convention: an answer with no citations has no grounded support.
    assert metrics.groundedness([], ["a"]) == 0.0


def test_groundedness_is_not_citation_precision() -> None:
    # A citation can be perfectly grounded and still irrelevant: that gap is
    # exactly what the two metrics are for.
    retrieved = ["a", "b"]
    cited = ["b"]
    relevant = ["a"]
    assert metrics.groundedness(cited, retrieved) == 1.0
    assert metrics.citation_precision(cited, relevant) == 0.0


# ---------------------------------------------------------------------------
# refusal
# ---------------------------------------------------------------------------


def test_is_refusal_detects_prompt_language() -> None:
    assert metrics.is_refusal("The evidence does not cover this.")
    assert metrics.is_refusal("I cannot answer that question from the retrieved claims.")
    assert not metrics.is_refusal("The trial found a 13 percent productivity gain.")


def test_refusal_accuracy() -> None:
    assert metrics.refusal_accuracy([True, True, False, False]) == 0.5
    assert metrics.refusal_accuracy([]) == 0.0
    assert metrics.refusal_accuracy([True]) == 1.0


def test_false_refusal_rate() -> None:
    assert metrics.false_refusal_rate([False, False, True]) == pytest.approx(1 / 3)
    assert metrics.false_refusal_rate([]) == 0.0


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def test_average_of_empty_is_zero() -> None:
    assert metrics.average([]) == 0.0
    assert metrics.average([0.5, 1.0]) == 0.75
