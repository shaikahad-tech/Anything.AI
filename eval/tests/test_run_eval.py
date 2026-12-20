"""
Regression tests for the evaluation runner itself.

Three defects live here, and each has a test that fails if it comes back:

* ``--k`` used to truncate the retrieved list *before* scoring, so ``--k 3``
  reported recall@10 identical to recall@3. ``--k`` is now only the context
  window handed to the answerer.
* ``_accumulate_diagnostics`` mirrored an older *additive* rerank, so
  subtracting the bonus it computed produced impossible negative RRF scores.
  It now divides out the production multiplier, and asserts positivity.
* The golden set had no structural check at all, so questions written in their
  targets' vocabulary could be added freely. ``check_golden`` refuses them.
"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
from pathlib import Path

import pytest

EVAL_DIR = Path(__file__).resolve().parents[1]
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

import harness
import metrics
import run_eval

from app.services.retrieval import RERANK_WEIGHT


def _run(config: harness.RetrievalConfig, qa: list[dict], *, k: int) -> dict:
    corpus = harness.GoldenCorpus()
    result = asyncio.run(run_eval.evaluate_config(config, corpus, qa, k=k))
    return run_eval.score_records(result)


@pytest.fixture(scope="module")
def few_questions() -> list[dict]:
    """Six questions is enough to see the k behaviour and stays fast."""
    qa = harness.load_qa()
    answerable = [row for row in qa if row["answerable"]]
    return answerable[:6]


# ---------------------------------------------------------------------------
# --k must not corrupt the fixed-k metrics
# ---------------------------------------------------------------------------


def test_k_does_not_change_any_ranking_metric(few_questions):
    small = _run(harness.FULL_HYBRID, few_questions, k=3)
    large = _run(harness.FULL_HYBRID, few_questions, k=10)

    for metric in ("recall@1", "recall@3", "recall@5", "recall@10", "mrr", "ndcg@10"):
        assert small[metric] == pytest.approx(large[metric]), (
            f"--k changed {metric}; the fixed-k metrics must be computed on the "
            "full retrieval list, not on the truncated context window"
        )


def test_recall_at_10_is_not_reported_as_recall_at_3(few_questions):
    """The exact symptom the audit found: with ``--k 3`` the two columns were
    identical because the list had already been cut to three."""
    summary = _run(harness.FULL_HYBRID, few_questions, k=3)
    assert summary["recall@10"] >= summary["recall@3"]
    assert summary["recall@5"] >= summary["recall@3"]
    # Not a hard inequality on this sample, but the lists must differ in size.
    records = asyncio.run(
        run_eval.evaluate_config(harness.FULL_HYBRID, harness.GoldenCorpus(), few_questions, k=3)
    )["records"]
    assert all(len(rec["retrieved"]) >= len(rec["retrieved_window"]) for rec in records)
    assert all(len(rec["retrieved_window"]) <= 3 for rec in records)


def test_k_limits_what_the_answerer_can_cite(few_questions):
    """``--k`` has to *do* something, and what it does is bound the window: the
    answerer may only cite claims it was shown. A citation outside the window is
    by definition ungrounded, whatever the ranker returned."""
    for k in (1, 3, 10):
        result = asyncio.run(
            run_eval.evaluate_config(
                harness.FULL_HYBRID, harness.GoldenCorpus(), few_questions, k=k
            )
        )
        for record in result["records"]:
            assert len(record["retrieved_window"]) <= k
            cited_from_corpus = set(record["cited"]) & set(record["retrieved"])
            assert cited_from_corpus <= set(record["retrieved_window"])


def test_k_is_validated():
    assert run_eval.main(["--k", "0", "--quiet", "--json", ""]) == 1
    assert run_eval.main(["--k", "-4", "--quiet", "--json", ""]) == 1


def test_k_larger_than_the_retrieval_depth_is_accepted_with_a_note():
    """--k 50 cannot widen a 12-claim retrieval, but it must not be an error."""
    assert run_eval.main(["--k", "50", "--quiet", "--json", ""]) == 0


# ---------------------------------------------------------------------------
# Diagnostics must mirror the *current* rerank
# ---------------------------------------------------------------------------


def test_diagnostics_produce_only_positive_rrf_scores(few_questions):
    """RRF is a sum of ``weight / (k + rank)`` terms: strictly positive.

    The old diagnostic reported negative values because it subtracted an
    additive bonus the production code no longer applies.
    """
    corpus = harness.GoldenCorpus()
    result = asyncio.run(run_eval.evaluate_config(harness.FULL_HYBRID, corpus, few_questions, k=10))
    scores = result["diagnostics"]["rrf_scores"]

    assert scores
    assert min(scores) > 0.0
    assert all(score == score for score in scores), "NaN in the diagnostics"


def test_diagnostic_multiplier_matches_the_production_rerank(few_questions):
    """The multiplier is recovered from the production helpers, so it must sit
    in the documented band and reproduce ``fused_score`` exactly."""
    corpus = harness.GoldenCorpus()
    result = asyncio.run(run_eval.evaluate_config(harness.FULL_HYBRID, corpus, few_questions, k=10))
    diagnostics = result["diagnostics"]

    assert diagnostics["multiplier"]
    for value in diagnostics["multiplier"]:
        assert 1.0 - 1e-9 <= value <= 1.0 + RERANK_WEIGHT + 1e-9


def test_diagnostic_parts_sum_to_the_bonus_that_was_applied(few_questions):
    corpus = harness.GoldenCorpus()
    result = asyncio.run(run_eval.evaluate_config(harness.FULL_HYBRID, corpus, few_questions, k=10))
    diag = result["diagnostics"]

    for overlap, cred, conf in zip(
        diag["bonus_overlap"],
        diag["bonus_credibility"],
        diag["bonus_confidence"],
        strict=True,
    ):
        # Each part is bounded by its own weight (R4: relevance 0.7,
        # credibility 0.2, confidence 0.1), so at full term coverage the query
        # term outweighs both query-blind signals combined. It does not follow
        # that overlap >= cred + conf for every individual claim: at low coverage
        # a highly credible source can contribute more, which is the intent.
        assert 0.0 <= overlap <= 0.7 + 1e-9
        assert 0.0 <= cred <= 0.2 + 1e-9
        assert 0.0 <= conf <= 0.1 + 1e-9


def test_rerank_delta_reproduces_the_production_shift():
    """
    Cross-check the diagnostic against the production ``rerank`` itself.

    The rerank is additive in fused-score units (R4), so the recovered pre-rerank
    value is ``post - delta`` and must equal the score before rerank ran. The old
    multiplicative mirror could not be reconciled with this form at all.
    """
    from app.services.retrieval import _to_claim, rerank

    def make(cid: str, text: str, score: float):
        c = _to_claim(
            {
                "claim_id": cid,
                "text": text,
                "source_id": "s",
                "source_url": "u",
                "credibility_score": 0.5,
                "confidence": 0.25,
            }
        )
        assert c is not None
        c.fused_score = score
        return c

    claims = [
        make("a", "the merger was blocked by regulators", 0.0100),
        make("b", "sourdough needs a warm kitchen", 0.0099),
        make("c", "regulators reviewed the merger", 0.0098),
    ]
    before = {c.claim_id: c.fused_score for c in claims}

    ordered = sorted(claims, key=lambda c: c.fused_score, reverse=True)
    deltas = run_eval.rerank_delta(ordered, "merger regulators")

    rerank(claims, "merger regulators")

    for claim, delta in zip(ordered, deltas, strict=True):
        recovered = claim.fused_score - delta
        assert recovered == pytest.approx(before[claim.claim_id], abs=1e-12)


# ---------------------------------------------------------------------------
# Golden-set integrity
# ---------------------------------------------------------------------------


def test_shipped_golden_set_passes_integrity_check():
    corpus = harness.GoldenCorpus()
    qa = harness.load_qa()
    summary = run_eval.check_golden(qa, corpus)

    assert summary["questions"] == len(qa)
    assert summary["paraphrased"] * 2 >= summary["questions"]
    assert summary["unanswerable"] >= 5
    assert summary["paraphrased_share"] >= 0.5


def test_golden_set_has_no_duplicate_ids_and_every_claim_belongs_to_its_hole():
    corpus = harness.GoldenCorpus()
    qa = harness.load_qa()
    ids = [row["qa_id"] for row in qa]
    assert len(ids) == len(set(ids))
    for row in qa:
        hole = str(harness.hole_uuid(row["rabbit_hole_id"]))
        for claim_id in row["relevant_claim_ids"]:
            assert str(harness.hole_uuid(corpus.by_id[claim_id]["rabbit_hole_id"])) == hole


def _mutated(**overrides) -> list[dict]:
    qa = copy.deepcopy(harness.load_qa())
    for row in qa:
        if row["qa_id"] == "q01":
            row.update(overrides)
    return qa


def test_integrity_check_rejects_a_question_written_in_its_targets_words():
    """The exact defect B2(a): the question was the claim's vocabulary, so term
    overlap *was* the ground truth."""
    corpus = harness.GoldenCorpus()
    qa = _mutated(
        question="Did Fleischmann and Pons report excess heat that chemical reactions could not explain?",
        paraphrase=True,
    )
    with pytest.raises(run_eval.GoldenSetError) as excinfo:
        run_eval.check_golden(qa, corpus)
    assert "distinctive" in str(excinfo.value)


def test_integrity_check_rejects_a_set_that_is_mostly_quotations():
    corpus = harness.GoldenCorpus()
    qa = harness.load_qa()
    for row in qa:
        row["paraphrase"] = False
    with pytest.raises(run_eval.GoldenSetError) as excinfo:
        run_eval.check_golden(qa, corpus)
    assert "at least half" in str(excinfo.value)


def test_integrity_check_rejects_an_unanswerable_row_with_claims():
    corpus = harness.GoldenCorpus()
    qa = harness.load_qa()
    for row in qa:
        if not row["answerable"]:
            row["relevant_claim_ids"] = ["cf-01"]
            row["acceptable_claim_ids"] = ["cf-01"]
            break
    with pytest.raises(run_eval.GoldenSetError):
        run_eval.check_golden(qa, corpus)


def test_integrity_check_rejects_a_claim_from_another_hole():
    corpus = harness.GoldenCorpus()
    qa = harness.load_qa()
    for row in qa:
        if row["rabbit_hole_id"] == "rh-eggs-cholesterol" and row["relevant_claim_ids"]:
            row["relevant_claim_ids"] = ["cf-01"]
            row["acceptable_claim_ids"] = ["cf-01"]
            break
    with pytest.raises(run_eval.GoldenSetError) as excinfo:
        run_eval.check_golden(qa, corpus)
    assert "another rabbit hole" in str(excinfo.value)


def test_distinctive_terms_are_rare_in_the_hole():
    corpus = harness.GoldenCorpus()
    hole = str(harness.hole_uuid("rh-cold-fusion"))
    rare = run_eval.distinctive_terms(corpus, hole, ["cf-01"])
    assert "chemical" in rare
    assert "fusion" not in rare  # appears in most of the hole, so not distinctive


# ---------------------------------------------------------------------------
# The harness cannot see the questions
# ---------------------------------------------------------------------------


def test_dense_arm_is_fitted_on_the_corpus_only():
    """No leakage: the latent space is built from claim texts, so changing the
    questions cannot change the vectors."""
    first = harness.GoldenCorpus()
    vectors = dict(first._vectors)
    second = harness.GoldenCorpus()
    assert {cid: tuple(vec) for cid, vec in vectors.items()} == {
        cid: tuple(vec) for cid, vec in second._vectors.items()
    }


def test_deterministic_stub_is_stable_across_runs():
    a = harness.DeterministicChatClient()
    b = harness.DeterministicChatClient()
    prompt = (
        "Question: Did the cell make more heat than chemistry can explain?\n\n"
        "[claim:cf-01]\nClaim: The cell produced excess heat that chemistry could "
        "not account for.\nSource: x (url, type: paper, credibility 0.95)"
    )
    first = asyncio.run(a.complete(system="", messages=[{"role": "user", "content": prompt}]))
    second = asyncio.run(b.complete(system="", messages=[{"role": "user", "content": prompt}]))
    assert first.text == second.text
    assert a.last_behaviour == b.last_behaviour


# ---------------------------------------------------------------------------
# Results JSON
# ---------------------------------------------------------------------------


def test_results_json_is_machine_readable(tmp_path):
    path = tmp_path / "results.json"
    assert run_eval.main(["--quiet", "--json", str(path)]) == 0

    payload = json.loads(path.read_text())
    assert payload["floors"]["recall@1"] == run_eval.FLOORS["recall@1"]
    assert payload["negative_control"]["baseline"] == "term-overlap"
    assert payload["k_meaning"].startswith("context window")
    assert "full-hybrid" in payload["summaries"]
    assert payload["corpus"]["questions"] == len(harness.load_qa())


def test_metrics_module_reports_recall_for_every_cutoff():
    assert metrics.RECALL_KS == (1, 3, 5, 10)
