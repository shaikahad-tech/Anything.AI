"""
The negative control — the part of the evaluation that makes it evidence.

The audit's finding was that a trivial term-overlap sort beat the shipped
pipeline on the old golden set and cleared every release floor. That means the
floors described the pipeline's output instead of gating it, and the golden set
measured vocabulary rather than retrieval.

The control is the fix: ``run_eval --baseline term-overlap`` runs the trivial
ranker through the same harness, metrics and floors, and the run FAILS if it
clears them. These tests pin the control in both directions:

* on the shipped golden set it passes (the ranker is materially below the floor);
* on a synthetic golden set whose questions quote their target claims, it fails
  (and says the golden set is too easy) — so the mechanism demonstrably works,
  rather than being a check that happens never to fire.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parents[1]
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

import baselines
import harness
import run_eval


def _synthetic_corpus() -> tuple[harness.GoldenCorpus, list[dict]]:
    """A deliberately gameable golden set: every question is its answer."""
    claims = [
        {
            "claim_id": "s-1",
            "text": "The 1989 calorimetry review attributed the excess heat to oxygen recombination.",
            "source_id": "src-1",
            "source_url": "https://example.invalid/1",
            "source_title": "Review",
            "source_type": "paper",
            "credibility_score": 0.9,
            "confidence": 0.9,
            "published_at": "1989-05-01",
            "rabbit_hole_id": "rh-synthetic",
            "edges": {"contradicts": [], "supports": []},
        },
        {
            "claim_id": "s-2",
            "text": "Palladium absorbs hydrogen and forms a hydride at room temperature.",
            "source_id": "src-2",
            "source_url": "https://example.invalid/2",
            "source_title": "Chemistry",
            "source_type": "paper",
            "credibility_score": 0.8,
            "confidence": 0.8,
            "published_at": "1990-01-01",
            "rabbit_hole_id": "rh-synthetic",
            "edges": {"contradicts": [], "supports": []},
        },
        {
            "claim_id": "s-3",
            "text": "The 2004 panel found no reproducible evidence of a nuclear process.",
            "source_id": "src-3",
            "source_url": "https://example.invalid/3",
            "source_title": "Panel",
            "source_type": "paper",
            "credibility_score": 0.9,
            "confidence": 0.85,
            "published_at": "2004-06-01",
            "rabbit_hole_id": "rh-synthetic",
            "edges": {"contradicts": [], "supports": []},
        },
    ]
    qa = [
        {
            "qa_id": "s-q1",
            "question": "What did the 1989 calorimetry review attribute the excess heat to?",
            "rabbit_hole_id": "rh-synthetic",
            "relevant_claim_ids": ["s-1"],
            "acceptable_claim_ids": ["s-1"],
            "answerable": True,
            "paraphrase": False,
            "style": "direct",
        },
        {
            "qa_id": "s-q2",
            "question": "What does palladium absorb to form a hydride at room temperature?",
            "rabbit_hole_id": "rh-synthetic",
            "relevant_claim_ids": ["s-2"],
            "acceptable_claim_ids": ["s-2"],
            "answerable": True,
            "paraphrase": False,
            "style": "direct",
        },
        {
            "qa_id": "s-q3",
            "question": "What did the 2004 panel find about reproducible evidence?",
            "rabbit_hole_id": "rh-synthetic",
            "relevant_claim_ids": ["s-3"],
            "acceptable_claim_ids": ["s-3"],
            "answerable": True,
            "paraphrase": False,
            "style": "direct",
        },
    ]
    return harness.GoldenCorpus(claims=claims), qa


def _summary_for(baseline: str, corpus, qa) -> dict:
    result = asyncio.run(
        run_eval.evaluate_config(
            harness.RetrievalConfig(name=baseline), corpus, qa, k=10, baseline=baseline
        )
    )
    return run_eval.score_records(result)


# ---------------------------------------------------------------------------
# The ranker is genuinely trivial
# ---------------------------------------------------------------------------


def test_term_overlap_ranker_implements_the_retriever_surface():
    corpus = harness.GoldenCorpus()
    ranker = baselines.build_baseline(baselines.TERM_OVERLAP, corpus)
    hole = str(harness.hole_uuid("rh-cold-fusion"))

    claims = asyncio.run(ranker.retrieve(hole, "excess heat from electrolysis"))

    assert claims, "a trivial ranker still has to return candidates"
    assert [c.claim_id for c in claims][:1]
    assert all(c.found_by == ["term-overlap"] for c in claims)
    # No fusion, no credibility, no graph: the score is the overlap count.
    assert all(c.fused_score == 0.0 for c in claims)


def test_term_overlap_ranker_returns_nothing_for_an_unrelated_query():
    corpus = harness.GoldenCorpus()
    ranker = baselines.build_baseline(baselines.TERM_OVERLAP, corpus)
    hole = str(harness.hole_uuid("rh-cold-fusion"))
    assert asyncio.run(ranker.retrieve(hole, "xylophone quokka")) == []


# ---------------------------------------------------------------------------
# On the shipped golden set: the control must pass (the ranker must lose)
# ---------------------------------------------------------------------------


def test_control_passes_on_the_shipped_golden_set():
    summary = _summary_for(baselines.TERM_OVERLAP, harness.GoldenCorpus(), harness.load_qa())

    ok, failures = run_eval.negative_control_verdict(summary)

    assert ok, f"the trivial ranker cleared the floors: {failures}"
    for metric in run_eval.NEGATIVE_CONTROL_METRICS:
        assert summary[metric] < run_eval.FLOORS[metric]


def test_cli_negative_control_mode_exits_zero():
    """``--baseline term-overlap`` on the shipped set: 0 means "the control did
    its job", not "the ranker passed"."""
    assert run_eval.main(["--baseline", "term-overlap", "--quiet", "--json", ""]) == 0


# ---------------------------------------------------------------------------
# On a gameable golden set: the control must fail, loudly
# ---------------------------------------------------------------------------


def test_control_fails_when_the_golden_set_is_its_targets_words():
    corpus, qa = _synthetic_corpus()

    # The structural check refuses this set before it is ever scored.
    try:
        run_eval.check_golden(qa, corpus)
    except run_eval.GoldenSetError as exc:
        assert "distinctive" in str(exc) or "at least half" in str(exc)
    else:  # pragma: no cover - the synthetic set is unambiguously too easy
        raise AssertionError("check_golden accepted a golden set that quotes its targets")

    summary = _summary_for(baselines.TERM_OVERLAP, corpus, qa)
    ok, failures = run_eval.negative_control_verdict(summary)

    assert summary["recall@1"] == 1.0, "the fixture must actually be gameable"
    assert not ok
    assert failures
    assert "term-overlap sort is enough" in " ".join(failures)


def test_control_verdict_rejects_a_marginal_pass():
    """A ranker that lands *just* under a floor is not a meaningful control:
    the margin has to be real, so being within CONTROL_MARGIN counts as a
    failure of the benchmark."""
    summary = {
        metric: run_eval.FLOORS[metric] - run_eval.CONTROL_MARGIN / 2
        for metric in run_eval.NEGATIVE_CONTROL_METRICS
    }
    ok, failures = run_eval.negative_control_verdict(summary)
    assert not ok
    assert all("too thin" in failure for failure in failures)


# ---------------------------------------------------------------------------
# The floors themselves
# ---------------------------------------------------------------------------


def test_ranking_floors_sit_above_the_control_and_below_the_pipeline():
    """The two-sided constraint, re-derived on every run.

    A floor must be reachable by the pipeline and unreachable by the trivial
    ranker. The old floors were only ever checked against the first half of
    that sentence, which is how a 0.40 recall@1 floor coexisted with a 0.8462
    trivial baseline.
    """
    corpus = harness.GoldenCorpus()
    qa = harness.load_qa()

    pipeline = run_eval.score_records(
        asyncio.run(run_eval.evaluate_config(harness.FULL_HYBRID, corpus, qa, k=10))
    )
    control = _summary_for(baselines.TERM_OVERLAP, corpus, qa)

    for metric in run_eval.NEGATIVE_CONTROL_METRICS:
        floor = run_eval.FLOORS[metric]
        assert floor <= pipeline[metric] - run_eval.REGRESSION_MARGIN, (
            f"{metric} floor {floor} is too close to the measured pipeline value "
            f"{pipeline[metric]:.4f}: a small regression would fail the gate"
        )
        assert floor >= control[metric] + run_eval.CONTROL_MARGIN, (
            f"{metric} floor {floor} is within {run_eval.CONTROL_MARGIN} of the "
            f"trivial ranker's {control[metric]:.4f}: a bag of words could pass"
        )
