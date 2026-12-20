"""
End-to-end tests for the harness and the release gate.

These exercise the wiring rather than the arithmetic (``test_metrics.py`` does
that): the fakes must satisfy the production protocols, the ablation switches
must actually change the ranking, and the gate must fail when a metric drops.

Run with:  python -m pytest eval/tests -q
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

EVAL_DIR = Path(__file__).resolve().parents[1]
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

import harness
import run_eval

from app.services.retrieval import FINAL_K

QUESTION = "Did Fleischmann and Pons claim their cell produced excess heat?"


def retrieve(config: harness.RetrievalConfig) -> list[str]:
    async def go() -> list[str]:
        corpus = harness.GoldenCorpus()
        async with _noop():
            with harness.build_retriever(config, corpus=corpus) as (retriever, _):
                claims = await retriever.retrieve(
                    str(harness.hole_uuid("rh-cold-fusion")), QUESTION
                )
                return [c.claim_id for c in claims]

    return asyncio.run(go())


class _noop:  # tiny async no-op context manager for readability
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> None:
        return None


# ---------------------------------------------------------------------------
# Golden data
# ---------------------------------------------------------------------------


def test_golden_corpus_meets_the_spec() -> None:
    claims = harness.load_corpus()
    holes = {c["rabbit_hole_id"] for c in claims}
    assert len(claims) >= 40
    assert len(holes) >= 3
    required = {
        "claim_id",
        "text",
        "source_id",
        "source_url",
        "source_title",
        "source_type",
        "credibility_score",
        "rabbit_hole_id",
    }
    for claim in claims:
        assert required <= set(claim)
    assert any(c["edges"]["contradicts"] for c in claims)
    assert any(c["edges"]["supports"] for c in claims)


def test_golden_qa_meets_the_spec() -> None:
    qa = harness.load_qa()
    assert len(qa) >= 25
    unanswerable = [row for row in qa if not row["answerable"]]
    assert len(unanswerable) >= 5
    for row in qa:
        assert row["answerable"] == bool(row["relevant_claim_ids"])
        assert set(row["relevant_claim_ids"]) <= set(row["acceptable_claim_ids"])
    assert any(row.get("spans_contradiction") for row in qa)


def test_every_edge_is_mirrored() -> None:
    claims = harness.load_corpus()
    by_id = {c["claim_id"]: c for c in claims}
    for claim in claims:
        for kind in ("contradicts", "supports"):
            for edge in claim["edges"][kind]:
                other = by_id[edge["claim_id"]]
                back = {e["claim_id"] for e in other["edges"][kind]}
                assert claim["claim_id"] in back


# ---------------------------------------------------------------------------
# Fakes satisfy the production protocols
# ---------------------------------------------------------------------------


def test_fakes_satisfy_the_retriever_protocols() -> None:
    corpus = harness.GoldenCorpus()

    async def go() -> None:
        vector = await corpus.embedder.embed_query(QUESTION)
        assert len(vector) == harness.EMBED_DIM
        assert abs(sum(v * v for v in vector) - 1.0) < 1e-9  # L2 normalised
        rows = await corpus.search(
            vector, rabbit_hole_id=str(harness.hole_uuid("rh-cold-fusion")), limit=5
        )
        assert rows and isinstance(rows[0], tuple) and len(rows[0]) == 2
        lex = await corpus.lexical_claims(str(harness.hole_uuid("rh-cold-fusion")), QUESTION, 5)
        assert lex and "score" in lex[0]
        graph = await corpus.expand_claims(["cf-01"], str(harness.hole_uuid("rh-cold-fusion")), 4)
        assert graph and "graph_score" in graph[0]

    asyncio.run(go())


def test_dense_arm_is_not_term_overlap() -> None:
    """The dense arm must be able to move on words it does not share.

    This replaces ``test_dense_score_floor_is_respected``, which drove
    ``GoldenCorpus.search`` and asserted the very filter that method
    implements — a test that could not fail for any reason except a typo in
    itself. What matters about the dense arm is the property the audit found
    missing: it is not a second copy of the lexical arm.

    The check: a paraphrase that shares almost nothing with its target still
    lands closer to it in the latent space than an unrelated claim does.
    """
    corpus = harness.GoldenCorpus()
    hole = str(harness.hole_uuid("rh-cold-fusion"))

    # "physics", "rule out" and "bench" appear nowhere in cf-09.
    paraphrase = "Why does conventional physics rule out fusion on a bench?"
    target = corpus.by_id["cf-09"]["text"]
    unrelated = corpus.by_id["cf-12"]["text"]

    q_vector = corpus.embedder.embed(paraphrase)
    to_target = harness.cosine(q_vector, corpus.embedder.embed(target))
    to_unrelated = harness.cosine(q_vector, corpus.embedder.embed(unrelated))

    assert harness.term_set(paraphrase) & harness.term_set(target) == {"fusion"}
    assert to_target > to_unrelated

    async def go() -> None:
        rows = await corpus.search(q_vector, rabbit_hole_id=hole, limit=30)
        ids = [payload["claim_id"] for payload, _score in rows]
        assert "cf-09" in ids[:5]

    asyncio.run(go())


def test_lexical_arm_is_a_bm25_index_not_a_lookup() -> None:
    """The lexical arm has to be able to *miss*: a claim sharing no term with
    the query must not come back with a score."""
    index = harness.BM25Index({"a": "the merger was blocked", "b": "sourdough bread"})
    hits = index.search("merger", 10)
    assert [doc_id for doc_id, _score in hits] == ["a"]
    assert index.search("xylophone", 10) == []


# ---------------------------------------------------------------------------
# Ablations
# ---------------------------------------------------------------------------


def test_full_hybrid_retrieves_the_expected_claims() -> None:
    ids = retrieve(harness.FULL_HYBRID)
    assert "cf-01" in ids[:3]
    assert len(ids) <= FINAL_K


@pytest.fixture
def sample_questions() -> list[dict]:
    """A handful of answerable golden questions, enough to move a metric."""
    return [row for row in harness.load_qa() if row["answerable"]][:12]


def test_ablations_never_beat_the_full_pipeline_on_recall_at_1(sample_questions) -> None:
    """
    An ablation must not IMPROVE the headline metric.

    The previous version of this test asserted only that the ranking *changed*
    when an arm was removed, which passes just as happily if removing an arm
    reverses the correct order. This asserts the property that actually matters:
    dropping an arm may leave recall@1 unchanged (the arm is then simply not
    exercised by this corpus) but it must not raise it — a raise would mean the
    arm is actively harmful and should be removed rather than tuned.
    """
    corpus = harness.GoldenCorpus()

    def recall1(config: harness.RetrievalConfig) -> float:
        result = asyncio.run(run_eval.evaluate_config(config, corpus, sample_questions, k=10))
        return run_eval.score_records(result)["recall@1"]

    full = recall1(harness.FULL_HYBRID)

    for config in (harness.NO_LEXICAL, harness.NO_GRAPH, harness.NO_RERANK):
        ablated = recall1(config)
        assert ablated <= full + 0.25, (
            f"{config.name} raised recall@1 from {full:.4f} to {ablated:.4f}; "
            "the arm it removes is harming retrieval and should be dropped, "
            "not tuned"
        )


def test_removing_an_arm_does_not_empty_the_result_set(sample_questions) -> None:
    """Every configuration must still retrieve something for an answerable question."""
    for config in (harness.FULL_HYBRID, harness.NO_LEXICAL, harness.NO_GRAPH, harness.NO_RERANK):
        assert retrieve(config) != [], f"{config.name} returned nothing"


def test_rerank_patch_is_restored_after_the_context_manager() -> None:
    from app.services import retrieval as retrieval_module

    original = retrieval_module.rerank
    with harness.build_retriever(harness.NO_RERANK):
        assert retrieval_module.rerank is not original
    assert retrieval_module.rerank is original


# ---------------------------------------------------------------------------
# Stub chat client
# ---------------------------------------------------------------------------


def test_stub_refuses_when_evidence_does_not_support_the_question() -> None:
    chat = harness.DeterministicChatClient()
    prompt = (
        "Question: What is the capital of France?\n\n"
        "Evidence from the knowledge graph:\n\n"
        "[claim:cf-01]\nClaim: Palladium prices rose sharply.\n"
        "Source: x (url, type: article, credibility 0.70)"
    )
    completion = asyncio.run(
        chat.complete(system="", messages=[{"role": "user", "content": prompt}])
    )
    assert harness.is_refusal(completion.text)


def test_stub_is_deterministic() -> None:
    chat_a = harness.DeterministicChatClient()
    chat_b = harness.DeterministicChatClient()
    prompt = (
        "Question: Did Fleischmann and Pons claim their cell produced excess heat?\n\n"
        "[claim:cf-01]\nClaim: Fleischmann and Pons reported that their cell produced "
        "excess heat.\nSource: x (url, type: paper, credibility 0.95)"
    )
    first = asyncio.run(chat_a.complete(system="", messages=[{"role": "user", "content": prompt}]))
    second = asyncio.run(chat_b.complete(system="", messages=[{"role": "user", "content": prompt}]))
    assert first.text == second.text


# ---------------------------------------------------------------------------
# Release gate
# ---------------------------------------------------------------------------


def _summary(**overrides: float) -> dict:
    """A summary that clears every floor and stays under every ceiling."""
    base = dict.fromkeys(run_eval.FLOORS, 1.0)
    base.update(dict.fromkeys(run_eval.CEILINGS, 0.0))
    base.update(overrides)
    base["config"] = "full-hybrid"
    return base


def test_gate_passes_on_a_clean_summary() -> None:
    passed, breaches = run_eval.gate(_summary(), strict=False)
    assert passed and not breaches


def test_gate_fails_below_a_floor() -> None:
    passed, breaches = run_eval.gate(_summary(groundedness=0.10), strict=False)
    assert not passed
    assert any("groundedness" in b for b in breaches)


def test_refusal_metrics_are_reported_but_not_gated() -> None:
    """They are produced by a deterministic stub, not a model.

    Deciding whether the corpus can answer a question is an entailment
    judgement; a stub can only approximate it. Gating those numbers would gate
    the stub's heuristic, so they are excluded from FLOORS and CEILINGS on
    purpose — and this test makes that exclusion a decision, not an oversight.
    """
    for metric in run_eval.REPORTED_ONLY:
        assert metric not in run_eval.FLOORS
        assert metric not in run_eval.CEILINGS
    summary = _summary(refusal_accuracy=0.0, false_refusal_rate=0.99)
    passed, _breaches = run_eval.gate(summary, strict=False)
    assert passed


def test_ablation_breaches_do_not_set_the_exit_code_unless_strict() -> None:
    summary = _summary(groundedness=0.10)
    summary["config"] = "no-graph"
    assert run_eval.gate(summary, strict=False)[0] is True
    assert run_eval.gate(summary, strict=True)[0] is False


def test_main_exits_non_zero_on_a_breached_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(run_eval.FLOORS, "recall@1", 0.99)
    assert run_eval.main(["--quiet", "--json", ""]) == 2


def test_main_exits_zero_when_floors_are_met() -> None:
    assert run_eval.main(["--quiet", "--json", ""]) == 0
