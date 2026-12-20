"""
Offline evaluation runner for the Rabbit Hole Mapper hybrid RAG pipeline.

Runs the **real** ``ClaimRetriever`` from ``api/app/services/retrieval.py`` and
the **real** ``RAGService`` citation-verification logic from
``api/app/services/rag.py`` against the golden corpus, with in-memory stores
(``eval/harness.py``) and a deterministic stubbed chat client. No network, no
API keys, no databases.

Usage
-----
    python eval/run_eval.py                     # full hybrid, k=10
    python eval/run_eval.py --k 5               # smaller context window
    python eval/run_eval.py --baseline term-overlap   # negative control
    python eval/run_eval.py --no-lexical        # ablation
    python eval/run_eval.py --no-graph
    python eval/run_eval.py --no-rerank
    python eval/run_eval.py --all               # every configuration + the control
    python eval/run_eval.py --failures          # per-question failure detail
    python eval/run_eval.py --diagnostics       # rerank decomposition

Exit codes
----------
    0  every gate metric met its floor (and, with ``--baseline``, the trivial
       ranker failed it, which is what the control requires)
    2  a gate was breached, or the negative control passed when it must not
    1  the harness could not run (bad golden data, missing api/ checkout)

The floors are release gates for the shipped (full-hybrid) configuration. An
ablation is expected to breach them — that is the point of running one — so
ablation rows are gated informationally and do not set the exit code unless
``--strict`` is passed. The ``term-overlap`` control is the opposite: it must
breach them, and the run fails if it does not.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import itertools
import json
import logging
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

EVAL_DIR = Path(__file__).resolve().parent
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

import harness  # noqa: I001 - puts api/ on sys.path before app.* is imported
import baselines
import metrics

from app.services.rag import RAGDeps, RAGService
from app.services.retrieval import (
    FINAL_K,
    RERANK_WEIGHT,
    _query_terms,
    _term_coverage,
)
from rhm_shared_types.models import ChatRequest


def configure_logging(level: str) -> None:
    """Route the production modules' structlog output to stderr, quietly.

    The pipeline logs every retrieval at INFO. That is right in production and
    noise in a metric table, so the default here is ERROR; ``--log-level INFO``
    brings the retrieval diagnostics back when debugging a specific question.
    """
    numeric = getattr(logging, level.upper(), logging.ERROR)
    try:
        import structlog
    except ImportError:  # pragma: no cover - harness supplies a shim
        return
    try:
        structlog.configure(
            wrapper_class=structlog.make_filtered_bound_logger(numeric),
            logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        )
    except (AttributeError, TypeError, ImportError):  # pragma: no cover - shim
        return


# ---------------------------------------------------------------------------
# Release floors, and the rule that keeps them honest.
#
# The previous floors were set *below the values the pipeline happened to
# produce*, so the gate described the output instead of gating it: a trivial
# term-overlap sort cleared all of them (recall@1 0.8462 against a 0.40 floor).
#
# Every floor here now satisfies two constraints at once:
#
#   floor  <=  measured full-hybrid  -  REGRESSION_MARGIN   (it can pass)
#   floor  >=  measured term-overlap +  CONTROL_MARGIN      (it can fail)
#
# ``test_floors_sit_between_the_pipeline_and_the_control`` in
# ``eval/tests/test_run_eval.py`` re-derives both constraints on every run, and
# ``--baseline term-overlap`` re-measures the control, so a floor can no longer
# drift below what a bag of words achieves without a test going red.
# ---------------------------------------------------------------------------

#: How far below the measured full-hybrid value each floor sits.
REGRESSION_MARGIN = 0.05

#: How far above the measured term-overlap value each ranking floor must sit.
CONTROL_MARGIN = 0.05

FLOORS: dict[str, float] = {
    "recall@1": 0.70,
    "recall@3": 0.85,
    "recall@5": 0.90,
    "recall@10": 0.95,
    "mrr": 0.80,
    "ndcg@10": 0.80,
    # Citation floors are regression floors only (measured - REGRESSION_MARGIN).
    # There is no trivial-ranker control for them: a ranker that returns ten
    # arbitrary claims can cite one of them by luck, so they cannot certify that
    # retrieval was earned. See REPORTED_ONLY for the two metrics that are not
    # gated at all, and eval/REPORT.md for the whole argument.
    "citation_precision": 0.45,
    "citation_recall": 0.65,
    "groundedness": 0.80,
}

#: Metrics where *lower* is better, with a ceiling instead of a floor.
CEILINGS: dict[str, float] = {}

#: Reported in the table, deliberately **not** gated.
#:
#: Refusal behaviour here is produced by ``harness.DeterministicChatClient``,
#: not by a language model. Deciding whether a question is answerable from the
#: retrieved evidence is an entailment judgement; a deterministic stub can only
#: approximate it with a lexical-plus-latent heuristic, and on a golden set of
#: paraphrases that heuristic cannot separate "the corpus is silent about duck
#: eggs" from "the question did not reuse the claim's words". Gating those two
#: numbers would gate the stub's heuristic and dress it up as retrieval quality,
#: so they are printed with their floors absent and discussed in eval/REPORT.md.
REPORTED_ONLY: tuple[str, ...] = ("refusal_accuracy", "false_refusal_rate")

#: The metrics that gate the exit code, in report order.
GATE_METRICS: tuple[str, ...] = tuple(FLOORS) + tuple(CEILINGS)

#: Ranking metrics the negative control must fail, with margin. Citation and
#: refusal metrics are excluded on purpose: a ranker that returns ten arbitrary
#: claims can still cite one of them, so those metrics say nothing about
#: whether the *ranking* was earned.
NEGATIVE_CONTROL_METRICS: tuple[str, ...] = (
    "recall@1",
    "recall@3",
    "recall@5",
    "recall@10",
    "mrr",
    "ndcg@10",
)


class GoldenSetError(RuntimeError):
    """The golden data violates the invariants the evaluation depends on."""


# ---------------------------------------------------------------------------
# Golden-set integrity
# ---------------------------------------------------------------------------


def distinctive_terms(
    corpus: harness.GoldenCorpus, rabbit_hole_id: str, claim_ids: list[str]
) -> set[str]:
    """Canonical terms of ``claim_ids`` that are rare inside their rabbit hole.

    "Distinctive" is defined mechanically, not editorially: a term that occurs
    in at most two claims of the hole (including the target) is one a reader
    could only have produced by reading that claim. A paraphrased question must
    not contain more than one of them.
    """
    from collections import Counter

    document_frequency: Counter[str] = Counter()
    term_sets = {
        claim["claim_id"]: harness.term_set(claim["text"])
        for claim in corpus.by_hole[rabbit_hole_id]
    }
    for terms in term_sets.values():
        for term in terms:
            document_frequency[term] += 1

    rare: set[str] = set()
    for claim_id in claim_ids:
        rare |= {t for t in term_sets[claim_id] if document_frequency[t] <= 2}
    return rare


def check_golden(qa_rows: list[dict[str, Any]], corpus: harness.GoldenCorpus) -> dict[str, Any]:
    """Assert the golden set is well-formed and not gameable by vocabulary.

    Raises ``GoldenSetError`` with every problem it finds. Returns a small
    summary for the run banner and the results JSON.
    """
    problems: list[str] = []
    seen: set[str] = set()
    paraphrase = 0
    answerable = 0

    for row in qa_rows:
        qa_id = row.get("qa_id", "<missing id>")
        if qa_id in seen:
            problems.append(f"{qa_id}: duplicate qa_id")
        seen.add(qa_id)

        hole = str(harness.hole_uuid(row["rabbit_hole_id"]))
        if hole not in corpus.by_hole:
            problems.append(f"{qa_id}: unknown rabbit hole {row['rabbit_hole_id']}")
            continue

        relevant = list(row.get("relevant_claim_ids") or [])
        acceptable = list(row.get("acceptable_claim_ids") or [])
        is_answerable = bool(row.get("answerable"))

        for claim_id in relevant + acceptable:
            claim = corpus.by_id.get(claim_id)
            if claim is None:
                problems.append(f"{qa_id}: unknown claim id {claim_id}")
            elif str(harness.hole_uuid(claim["rabbit_hole_id"])) != hole:
                problems.append(f"{qa_id}: claim {claim_id} belongs to another rabbit hole")
        if not set(relevant) <= set(acceptable):
            problems.append(f"{qa_id}: relevant ids are not a subset of acceptable ids")

        if is_answerable:
            answerable += 1
            if not relevant:
                problems.append(f"{qa_id}: answerable question with no relevant claims")
        elif relevant or acceptable:
            problems.append(f"{qa_id}: unanswerable question with relevant claims")

        if row.get("paraphrase"):
            paraphrase += 1
            if not is_answerable:
                problems.append(f"{qa_id}: paraphrase flag on an unanswerable question")
                continue
            shared = harness.term_set(row["question"]) & distinctive_terms(corpus, hole, relevant)
            if len(shared) > 1:
                problems.append(
                    f"{qa_id}: marked paraphrase but reuses "
                    f"{len(shared)} distinctive terms of its target: {sorted(shared)}"
                )

    total = len(qa_rows)
    if total == 0:
        problems.append("golden set is empty")
    elif paraphrase * 2 < total:
        problems.append(
            f"only {paraphrase}/{total} questions avoid their target's distinctive "
            "vocabulary; at least half must, or term overlap is the ground truth"
        )
    if problems:
        raise GoldenSetError("golden set failed validation:\n  - " + "\n  - ".join(problems))

    return {
        "questions": total,
        "answerable": answerable,
        "unanswerable": total - answerable,
        "paraphrased": paraphrase,
        "paraphrased_share": round(paraphrase / total, 4) if total else 0.0,
    }


# ---------------------------------------------------------------------------
# Evaluation of one configuration
# ---------------------------------------------------------------------------


class _WindowRetriever:
    """Wrap a retriever and expose only the top-``k`` claims to the RAG service.

    This is what ``--k`` means: the size of the context window the answer may
    cite from. It deliberately does **not** touch the list the ranking metrics
    are computed on — truncating that list before scoring is the defect that
    made ``--k 3`` report recall@10 equal to recall@3.
    """

    def __init__(self, inner: Any, k: int) -> None:
        self._inner = inner
        self._k = k

    async def retrieve(self, rabbit_hole_id: str, query: str) -> list[Any]:
        claims = await self._inner.retrieve(rabbit_hole_id, query)
        return claims[: self._k]


@contextlib.contextmanager
def _retriever_for(
    config: harness.RetrievalConfig,
    corpus: harness.GoldenCorpus,
    baseline: str | None,
) -> Iterator[Any]:
    if baseline:
        yield baselines.build_baseline(baseline, corpus)
        return
    with harness.build_retriever(config, corpus=corpus) as (retriever, _corpus):
        yield retriever


async def evaluate_config(
    config: harness.RetrievalConfig,
    corpus: harness.GoldenCorpus,
    qa_rows: list[dict[str, Any]],
    *,
    k: int,
    baseline: str | None = None,
) -> dict[str, Any]:
    """Run every golden question through the pipeline once. Returns raw records."""
    records: list[dict[str, Any]] = []
    diagnostics = {
        "rrf_scores": [],
        "multiplier": [],
        "bonus_overlap": [],
        "bonus_credibility": [],
        "bonus_confidence": [],
        "provenance": {},  # "dense+lexical" -> [slots, relevant_slots]
        "lexical_rows": [],
        "lexical_single_term": [],
    }
    with _retriever_for(config, corpus, baseline) as retriever:
        chat = harness.DeterministicChatClient(embedder=corpus.embedder)
        service = RAGService(RAGDeps(retriever=_WindowRetriever(retriever, k), chat=chat))

        for row in qa_rows:
            rh_uuid = harness.hole_uuid(row["rabbit_hole_id"])
            rh_key = str(rh_uuid)
            question = row["question"]

            # The FULL list: fixed-k ranking metrics are computed from this.
            retrieved = await retriever.retrieve(rh_key, question)
            retrieved_ids = [c.claim_id for c in retrieved]

            response = await service.answer(
                ChatRequest(rabbit_hole_id=rh_uuid, message=question),
                rabbit_hole_id=rh_uuid,
            )
            # Diagnostics are restricted to answerable questions: "relevant" is
            # only defined where a ground-truth answer exists, and mixing in the
            # unanswerable rows would understate every arm's precision.
            if row["answerable"] and baseline is None:
                _accumulate_diagnostics(diagnostics, retrieved, question, row)
            if baseline is None:
                await _accumulate_lexical_diagnostics(diagnostics, corpus, rh_key, question)

            cited_ids = [c.claim_id for c in response.citations]
            verified = [c.claim_id for c in response.citations if c.verified]
            refused = harness.is_refusal(response.answer)

            records.append(
                {
                    "qa_id": row["qa_id"],
                    "question": question,
                    "rabbit_hole": row["rabbit_hole_id"],
                    "answerable": bool(row["answerable"]),
                    "relevant": list(row["relevant_claim_ids"]),
                    "acceptable": list(
                        row.get("acceptable_claim_ids") or row["relevant_claim_ids"]
                    ),
                    "retrieved": retrieved_ids,
                    "retrieved_window": retrieved_ids[:k],
                    "cited": cited_ids,
                    "verified_citations": verified,
                    "refused": refused,
                    "answer": response.answer,
                    "stub_behaviour": chat.last_behaviour,
                }
            )
    return {"config": config.name, "k": k, "records": records, "diagnostics": diagnostics}


async def _accumulate_lexical_diagnostics(
    acc: dict[str, Any], corpus: Any, rabbit_hole_id: str, question: str
) -> None:
    """Measure how selective the lexical arm is.

    The dense arm applies ``DENSE_SCORE_FLOOR``; the lexical arm has no
    equivalent, so a single-token BM25 match enters fusion at full rank weight.
    Counting rows that match only one query term quantifies that.
    """
    rows = await corpus.lexical_claims(rabbit_hole_id, question, 30)
    query_terms = {t for t in re.findall(r"[a-z0-9]{3,}", question.lower())}
    single = 0
    for row in rows:
        text_terms = set(re.findall(r"[a-z0-9]{3,}", str(row.get("text", "")).lower()))
        if len(query_terms & text_terms) <= 1:
            single += 1
    acc["lexical_rows"].append(len(rows))
    acc["lexical_single_term"].append(single)


def rerank_multiplier(claim: Any, question: str) -> tuple[float, dict[str, float]]:
    """
    Deprecated: the rerank is no longer multiplicative.

    ``retrieval.rerank`` now adds ``RERANK_WEIGHT * step * bonus`` in fused-score
    units, where ``step`` is one mean adjacent gap across the whole result list.
    A per-claim multiplier cannot express that, so this function is kept only as
    a compatibility shim that reports the *effective* ratio for a claim already
    carrying its post-rerank score. New code must use :func:`rerank_delta`.
    """
    parts = _rerank_parts(claim, question)
    return 1.0, parts


def _rerank_parts(claim: Any, question: str) -> dict[str, float]:
    """Decompose the rerank bonus for one claim, using the production helpers."""
    terms = _query_terms(question)
    parts = {"overlap": 0.0, "credibility": 0.0, "confidence": 0.0}
    if terms:
        covered = _term_coverage(claim.text, terms)
        if covered:
            parts["overlap"] = 0.7 * (covered / len(terms))
    if claim.credibility_score is not None:
        parts["credibility"] = 0.2 * max(0.0, min(1.0, claim.credibility_score))
    if claim.confidence is not None:
        parts["confidence"] = 0.1 * max(0.0, min(1.0, claim.confidence))
    return parts


def rerank_delta(ordered: list[Any], question: str) -> list[float]:
    """
    The additive shift ``retrieval.rerank`` applied to each claim, in order.

    Mirrors the production form exactly: ``RERANK_WEIGHT * step * bonus`` where
    ``step`` is the mean adjacent gap of the *ordered* list. Subtracting this
    recovers the pre-rerank RRF score, which is strictly positive.
    """
    if not ordered:
        return []
    gaps = [max(a.fused_score - b.fused_score, 0.0) for a, b in itertools.pairwise(ordered)]
    step = (sum(gaps) / len(gaps)) if gaps else max(ordered[0].fused_score, 1e-6) * 0.01
    step = step or 1e-6
    return [RERANK_WEIGHT * step * sum(_rerank_parts(c, question).values()) for c in ordered]


def _accumulate_diagnostics(
    acc: dict[str, Any],
    retrieved: list[Any],
    question: str,
    row: dict[str, Any],
) -> None:
    """Decompose the rerank multiplier on the claims that were actually returned.

    ``rerank`` multiplies ``fused_score`` by ``1 + RERANK_WEIGHT * bonus``, so
    the pre-rerank RRF value is recovered by dividing it back out. RRF is a sum
    of ``weight / (k + rank)`` terms and is therefore strictly positive; the
    assertion below makes that invariant explicit, because the previous version
    of this function reported impossible negative RRF scores.
    """
    relevant = set(row["relevant_claim_ids"])
    window = retrieved[:10]
    deltas = rerank_delta(window, question)
    for claim, delta in zip(window, deltas, strict=False):
        parts = _rerank_parts(claim, question)
        multiplier = 1.0
        rrf = claim.fused_score - delta
        if claim.fused_score > 0.0 and rrf <= 0.0:  # pragma: no cover - invariant
            raise AssertionError(
                f"impossible RRF score {rrf!r} for {claim.claim_id}: RRF is strictly positive"
            )
        acc["rrf_scores"].append(rrf)
        acc["multiplier"].append(multiplier)
        acc["bonus_overlap"].append(parts["overlap"])
        acc["bonus_credibility"].append(parts["credibility"])
        acc["bonus_confidence"].append(parts["confidence"])

        key = "+".join(sorted(claim.found_by)) or "none"
        slots = acc["provenance"].setdefault(key, [0, 0])
        slots[0] += 1
        if claim.claim_id in relevant:
            slots[1] += 1


def score_records(result: dict[str, Any]) -> dict[str, Any]:
    """Turn raw per-question records into the metric table."""
    per_question: list[dict[str, Any]] = []
    buckets: dict[str, list[float]] = {name: [] for name in (*metrics.RECALL_KS, "mrr", "ndcg")}
    cite_p: list[float] = []
    cite_r: list[float] = []
    grounded: list[float] = []
    unanswerable_refusals: list[bool] = []
    answerable_refusals: list[bool] = []

    for rec in result["records"]:
        row: dict[str, Any] = {
            "qa_id": rec["qa_id"],
            "question": rec["question"],
            "answerable": rec["answerable"],
            "refused": rec["refused"],
            "cited": rec["cited"],
            "retrieved": rec["retrieved"],
            "relevant": rec["relevant"],
            "stub_behaviour": rec["stub_behaviour"],
        }
        if rec["answerable"]:
            relevant = rec["relevant"]
            # Ranking metrics always use the full retrieval list, whatever
            # --k was set to. --k only changes the citation context window.
            retrieved = rec["retrieved"]
            for kk in metrics.RECALL_KS:
                buckets[kk].append(metrics.recall_at_k(retrieved, relevant, kk))
            buckets["mrr"].append(metrics.mean_reciprocal_rank(retrieved, relevant))
            buckets["ndcg"].append(metrics.ndcg_at_k(retrieved, relevant, 10))
            answerable_refusals.append(rec["refused"])

            # Citation metrics are scored over *answers*, not refusals.
            if not rec["refused"]:
                cited = rec["cited"]
                window = rec["retrieved_window"]
                cp = metrics.citation_precision(cited, rec["acceptable"])
                cr = metrics.citation_recall(cited, relevant)
                g = metrics.groundedness(cited, window)
                cite_p.append(cp)
                cite_r.append(cr)
                grounded.append(g)
                row.update(citation_precision=cp, citation_recall=cr, groundedness=g)
            else:
                row["citation_precision"] = None
        else:
            unanswerable_refusals.append(rec["refused"])
        per_question.append(row)

    summary = {
        "config": result["config"],
        "k": result["k"],
        "n_questions": len(result["records"]),
        "n_answerable": sum(1 for r in result["records"] if r["answerable"]),
        "n_unanswerable": sum(1 for r in result["records"] if not r["answerable"]),
        "n_answers_scored": len(cite_p),
        "recall@1": metrics.average(buckets[1]),
        "recall@3": metrics.average(buckets[3]),
        "recall@5": metrics.average(buckets[5]),
        "recall@10": metrics.average(buckets[10]),
        "mrr": metrics.average(buckets["mrr"]),
        "ndcg@10": metrics.average(buckets["ndcg"]),
        "citation_precision": metrics.average(cite_p),
        "citation_recall": metrics.average(cite_r),
        "groundedness": metrics.average(grounded),
        "refusal_accuracy": metrics.refusal_accuracy(unanswerable_refusals),
        "false_refusal_rate": metrics.false_refusal_rate(answerable_refusals),
        "per_question": per_question,
        "diagnostics": result["diagnostics"],
    }
    return summary


# ---------------------------------------------------------------------------
# Presentation
# ---------------------------------------------------------------------------

METRIC_ROWS: tuple[tuple[str, str], ...] = (
    ("recall@1", "recall@1"),
    ("recall@3", "recall@3"),
    ("recall@5", "recall@5"),
    ("recall@10", "recall@10"),
    ("mrr", "MRR"),
    ("ndcg@10", "nDCG@10"),
    ("citation_precision", "citation precision"),
    ("citation_recall", "citation recall"),
    ("groundedness", "groundedness"),
    ("refusal_accuracy", "refusal accuracy"),
    ("false_refusal_rate", "false refusal rate"),
)

CONFIG_ORDER = ("full-hybrid", "no-lexical", "no-graph", "no-rerank")

#: Column label for the trivial ranker in the combined table.
CONTROL_LABEL = "control:overlap"


def print_table(summaries: dict[str, dict[str, Any]], extra: tuple[str, ...] = ()) -> None:
    ordered = [c for c in (*CONFIG_ORDER, *extra) if c in summaries]
    ordered += [name for name in summaries if name not in ordered]
    names = ordered
    label_w = max(len(label) for _, label in METRIC_ROWS) + 2
    col_w = max(14, max(len(n) for n in names) + 2)
    header = "metric".ljust(label_w) + "".join(n.rjust(col_w) for n in names) + "   floor"
    print(header)
    print("-" * len(header))
    for key, label in METRIC_ROWS:
        line = label.ljust(label_w)
        for name in names:
            line += f"{summaries[name][key]:>{col_w}.4f}"
        if key in FLOORS:
            line += f"   >= {FLOORS[key]:.2f}"
        elif key in CEILINGS:
            line += f"   <= {CEILINGS[key]:.2f}"
        elif key in REPORTED_ONLY:
            line += "   (not gated)"
        print(line)


def print_deltas(summaries: dict[str, dict[str, Any]]) -> None:
    if "full-hybrid" not in summaries:
        return
    base = summaries["full-hybrid"]
    others = [c for c in CONFIG_ORDER if c in summaries and c != "full-hybrid"]
    if not others:
        return
    print("\nChange vs full-hybrid (percentage points; negative = the arm helps)")
    label_w = max(len(label) for _, label in METRIC_ROWS) + 2
    col_w = 14
    print("metric".ljust(label_w) + "".join(n.rjust(col_w) for n in others))
    print("-" * (label_w + col_w * len(others)))
    for key, label in METRIC_ROWS:
        line = label.ljust(label_w)
        for name in others:
            delta = (summaries[name][key] - base[key]) * 100.0
            line += f"{delta:>+{col_w}.2f}"
        print(line)


def gate(summary: dict[str, Any], *, strict: bool) -> tuple[bool, list[str]]:
    """Return (passed, breach descriptions) for one configuration."""
    breaches: list[str] = []
    for key, floor in FLOORS.items():
        if summary[key] < floor:
            breaches.append(f"{key}={summary[key]:.4f} < floor {floor:.2f}")
    for key, ceiling in CEILINGS.items():
        if summary[key] > ceiling:
            breaches.append(f"{key}={summary[key]:.4f} > ceiling {ceiling:.2f}")
    if summary["config"] == "full-hybrid" or strict:
        return (not breaches), breaches
    return True, breaches


def negative_control_verdict(summary: dict[str, Any]) -> tuple[bool, list[str]]:
    """Did the trivial ranker fail the way it must?

    Returns ``(passed, failures)``. ``passed`` means the control *did its job*:
    every ranking metric sits at least ``CONTROL_MARGIN`` below its floor. A
    ranker that clears a floor means the golden set can be beaten by vocabulary
    overlap, so the evaluation proves nothing and must not report success.
    """
    failures: list[str] = []
    for key in NEGATIVE_CONTROL_METRICS:
        ceiling = FLOORS[key] - CONTROL_MARGIN
        if summary[key] >= FLOORS[key]:
            failures.append(
                f"{key}={summary[key]:.4f} clears the floor {FLOORS[key]:.2f} — "
                "a term-overlap sort is enough to pass this benchmark"
            )
        elif summary[key] > ceiling:
            failures.append(
                f"{key}={summary[key]:.4f} is within {CONTROL_MARGIN:.2f} of the floor "
                f"{FLOORS[key]:.2f}; the margin against a trivial ranker is too thin"
            )
    return (not failures), failures


def print_diagnostics(summaries: dict[str, dict[str, Any]]) -> None:
    """Decompose the rerank multiplier and the per-arm provenance of the top-10."""
    base = summaries.get("full-hybrid")
    if base is None:
        return
    diag = base["diagnostics"]
    if not diag["rrf_scores"]:
        return

    def mean(values: list[float]) -> float:
        return sum(values) / len(values) if values else 0.0

    rrf = mean(diag["rrf_scores"])
    parts = {
        "lexical overlap (0.5*w)": mean(diag["bonus_overlap"]),
        "credibility (0.3*c)": mean(diag["bonus_credibility"]),
        "extractor confidence (0.2*c)": mean(diag["bonus_confidence"]),
    }
    print("\nRerank diagnostics (full-hybrid, top-10 per question)")
    print(f"  mean pre-rerank RRF score      : {rrf:.6f}")
    for label, value in parts.items():
        print(f"  mean {label:<28s}: {value:.4f}")
    bonus = sum(parts.values())
    print(f"  mean rerank bonus (pre-clamp)  : {bonus:.4f}")
    print(f"  mean multiplier                : {mean(diag['multiplier']):.4f}")
    print(
        f"  multiplier headroom            : 1.00 .. {1.0 + RERANK_WEIGHT:.2f}"
        "   (a tie-breaker cannot override fusion by more than this)"
    )
    # Deliberately no "bonus / RRF" ratio: the bonus is applied as a
    # multiplier, so its size relative to the fused score does not tell you how
    # far it can move a claim. The headroom above does.
    del rrf

    negative = [score for score in diag["rrf_scores"] if score <= 0]
    print(
        f"  RRF scores <= 0                : {len(negative)}"
        "   (RRF is a sum of positive terms; must be zero)"
    )

    lex_rows = sum(diag["lexical_rows"])
    lex_single = sum(diag["lexical_single_term"])
    if lex_rows:
        print(
            f"\nLexical arm selectivity: {lex_single}/{lex_rows} returned rows "
            f"({lex_single / lex_rows:.0%}) match at most one query term"
        )

    print("\nTop-10 slot provenance (full-hybrid)")
    print("  found by                 slots   relevant   precision")
    for key, (slots, hits) in sorted(diag["provenance"].items(), key=lambda kv: -kv[1][0]):
        precision = hits / slots if slots else 0.0
        print(f"  {key:<22s} {slots:>6d} {hits:>10d} {precision:>11.2f}")

    # Contradiction-spanning subset, across every configuration run.
    qa = {row["qa_id"]: row for row in harness.load_qa()}
    subset = [qid for qid, row in qa.items() if row.get("spans_contradiction")]
    if not subset:
        return
    names = [c for c in CONFIG_ORDER if c in summaries]
    print(f"\nContradiction-spanning subset (n={len(subset)}): recall@5")
    for name in names:
        rows = {r["qa_id"]: r for r in summaries[name]["per_question"]}
        values = []
        for qid in subset:
            row = rows.get(qid)
            if row is None or not row["answerable"]:
                continue
            top5 = set(row["retrieved"][:5])
            values.append(len(top5 & set(row["relevant"])) / len(row["relevant"]))
        print(f"  {name:<16s} {metrics.average(values):.4f}")


def print_failures(summary: dict[str, Any], records: list[dict[str, Any]]) -> None:
    print(f"\nPer-question detail — {summary['config']}")
    by_id = {r["qa_id"]: r for r in records}
    for row in summary["per_question"]:
        rec = by_id[row["qa_id"]]
        if not rec["answerable"]:
            status = "refused (correct)" if rec["refused"] else "ANSWERED (should refuse)"
            print(f"  {rec['qa_id']}  unanswerable  {status}  cited={rec['cited']}")
            continue
        hit = len(set(rec["retrieved"][:5]) & set(rec["relevant"]))
        status = "ok" if hit == len(rec["relevant"]) else "miss"
        print(
            f"  {rec['qa_id']}  recall@5={hit}/{len(rec['relevant'])}  {status}"
            f"  retrieved={rec['retrieved'][:5]}  relevant={rec['relevant']}"
            f"  cited={rec['cited']}  stub={rec['stub_behaviour']}"
        )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="run_eval",
        description="Offline RAG evaluation for Rabbit Hole Mapper.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument(
        "--k",
        type=int,
        default=10,
        help=(
            "size of the context window handed to the answerer, i.e. how many "
            "retrieved claims the answer may cite. recall@1/3/5/10, MRR and "
            "nDCG@10 are always computed on the full retrieval list and are "
            f"unaffected (retrieval returns at most {FINAL_K}). Default 10."
        ),
    )
    p.add_argument(
        "--baseline",
        choices=sorted(baselines.BASELINES),
        default=None,
        help=(
            "run a trivial ranker instead of the pipeline. 'term-overlap' is the "
            "negative control: the run FAILS if it clears the ranking floors."
        ),
    )
    p.add_argument("--no-lexical", action="store_true", help="ablate the Neo4j lexical arm")
    p.add_argument("--no-graph", action="store_true", help="ablate graph expansion")
    p.add_argument("--no-rerank", action="store_true", help="ablate the rerank stage")
    p.add_argument(
        "--all",
        action="store_true",
        help="run full-hybrid, all three ablations and the term-overlap control",
    )
    p.add_argument(
        "--strict",
        action="store_true",
        help="apply the release floors to ablation runs too (they normally breach them)",
    )
    p.add_argument("--failures", action="store_true", help="print per-question detail")
    p.add_argument(
        "--diagnostics",
        action="store_true",
        help="decompose the rerank multiplier and show per-arm provenance of the top-10",
    )
    p.add_argument(
        "--json",
        default=str(EVAL_DIR / "results.json"),
        help="write machine-readable results here (default eval/results.json)",
    )
    p.add_argument(
        "--log-level",
        default="ERROR",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="verbosity of the production modules' logs (default ERROR)",
    )
    p.add_argument("--quiet", action="store_true", help="suppress the per-config banner")
    return p


def _config_name(args: argparse.Namespace) -> str:
    parts = []
    if args.no_lexical:
        parts.append("no-lexical")
    if args.no_graph:
        parts.append("no-graph")
    if args.no_rerank:
        parts.append("no-rerank")
    return "+".join(parts) if parts else "full-hybrid"


async def main_async(args: argparse.Namespace) -> int:
    if args.k < 1:
        print("error: --k must be >= 1", file=sys.stderr)
        return 1
    if args.k > FINAL_K:
        print(
            f"note: --k {args.k} exceeds the {FINAL_K} claims retrieval returns; "
            f"the window will be {FINAL_K} claims.",
            file=sys.stderr,
        )

    corpus = harness.GoldenCorpus()
    qa_rows = harness.load_qa()

    try:
        golden = check_golden(qa_rows, corpus)
    except GoldenSetError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    selected: list[harness.RetrievalConfig] = []
    if args.all:
        selected = [harness.CONFIGS[name] for name in CONFIG_ORDER]
    elif args.baseline is None:
        selected = [
            harness.RetrievalConfig(
                name=_config_name(args),
                use_lexical=not args.no_lexical,
                use_graph=not args.no_graph,
                use_rerank=not args.no_rerank,
            )
        ]

    summaries: dict[str, dict[str, Any]] = {}
    all_records: dict[str, list[dict[str, Any]]] = {}

    if not args.quiet:
        print("Rabbit Hole Mapper — offline RAG evaluation")
        print(
            f"corpus: {len(corpus.claims)} claims / {len(corpus.by_hole)} rabbit holes"
            f" · qa: {golden['questions']} questions ({golden['answerable']} answerable, "
            f"{golden['unanswerable']} unanswerable) · k={args.k}"
        )
        print(
            f"golden set: {golden['paraphrased']}/{golden['questions']} questions "
            f"({golden['paraphrased_share']:.0%}) avoid their target's distinctive "
            "vocabulary (required: at least half)"
        )
        print("stores: in-memory fakes (BM25 lexical, LSA-surrogate dense, graph edges)")
        print("llm: deterministic stub with a fixed citation policy")
        print()

    control_summary: dict[str, Any] | None = None
    if args.baseline is not None:
        name = args.baseline
        config = harness.RetrievalConfig(name=name)
        result = await evaluate_config(config, corpus, qa_rows, k=args.k, baseline=name)
        summary = score_records(result)
        summaries[name] = summary
        all_records[name] = result["records"]
        control_summary = summary
    else:
        for config in selected:
            result = await evaluate_config(config, corpus, qa_rows, k=args.k)
            summary = score_records(result)
            summaries[config.name] = summary
            all_records[config.name] = result["records"]

        if args.all:
            result = await evaluate_config(
                harness.RetrievalConfig(name=CONTROL_LABEL),
                corpus,
                qa_rows,
                k=args.k,
                baseline=baselines.TERM_OVERLAP,
            )
            summaries[CONTROL_LABEL] = score_records(result)
            all_records[CONTROL_LABEL] = result["records"]
            control_summary = summaries[CONTROL_LABEL]

    if control_summary is not None and args.baseline is not None:
        print_table({args.baseline: control_summary})
    else:
        print_table(summaries, extra=(CONTROL_LABEL,) if args.all else ())
        print_deltas(summaries)

    # Gate report
    exit_code = 0
    print()
    for name in [*CONFIG_ORDER, CONTROL_LABEL]:
        if name not in summaries or (args.baseline is not None and name != args.baseline):
            continue
        summary = summaries[name]
        passed, breaches = gate(summary, strict=args.strict)
        if summary["config"] == "full-hybrid" or args.strict:
            tag = "PASS" if passed else "FAIL"
            if not passed:
                exit_code = 2
            print(f"gate [{name}]: {tag}")
            for breach in breaches:
                print(f"  - {breach}")
        else:
            tag = (
                "within floors" if not breaches else f"{len(breaches)} floor(s) breached (expected)"
            )
            print(f"gate [{name}]: {tag}")
            for breach in breaches:
                print(f"  - {breach}")

    # The negative control: the point of the whole exercise.
    if control_summary is not None:
        ok, failures = negative_control_verdict(control_summary)
        label = args.baseline or CONTROL_LABEL
        print()
        if ok:
            print(f"negative control [{label}]: PASS — the trivial ranker is below every floor")
            for key in NEGATIVE_CONTROL_METRICS:
                print(
                    f"  - {key}={control_summary[key]:.4f} < floor {FLOORS[key]:.2f}"
                    f" (margin {FLOORS[key] - control_summary[key]:+.4f})"
                )
        else:
            print(f"negative control [{label}]: FAIL — the golden set is too easy to be evidence")
            for failure in failures:
                print(f"  - {failure}")
            print(
                "  A ranker that only counts question words in a claim must not be able "
                "to clear the release floors. Rebuild the affected questions so they do "
                "not reuse their target claim's distinctive vocabulary (see eval/REPORT.md)."
            )
            exit_code = 2

    # Weakest metric on the shipped configuration
    if "full-hybrid" in summaries:
        base = summaries["full-hybrid"]
        scored = [
            (key, base[key])
            for key, _ in METRIC_ROWS
            if key not in REPORTED_ONLY and key not in CEILINGS
        ]
        weakest_key, weakest_value = min(scored, key=lambda kv: kv[1])
        print(f"\nweakest metric on full-hybrid: {weakest_key} = {weakest_value:.4f}")
        print(
            f"answers scored for citation metrics: {base['n_answers_scored']}"
            f"/{base['n_answerable']} answerable questions"
        )

    if args.diagnostics:
        print_diagnostics(summaries)

    if args.failures:
        for name in [*CONFIG_ORDER, CONTROL_LABEL, *summaries]:
            if name in summaries and name in all_records:
                print_failures(summaries[name], all_records[name])

    if args.json:
        payload = {
            "k": args.k,
            "k_meaning": "context window for citation metrics; ranking metrics use the full list",
            "corpus": {
                "claims": len(corpus.claims),
                "rabbit_holes": len(corpus.by_hole),
                "questions": golden["questions"],
                "paraphrased": golden["paraphrased"],
            },
            "floors": FLOORS,
            "ceilings": CEILINGS,
            "negative_control": {
                "baseline": baselines.TERM_OVERLAP,
                "metrics": list(NEGATIVE_CONTROL_METRICS),
                "margin": CONTROL_MARGIN,
                "passed": (
                    negative_control_verdict(control_summary)[0]
                    if control_summary is not None
                    else None
                ),
            },
            "summaries": {
                name: {k2: v for k2, v in s.items() if k2 != "per_question"}
                for name, s in summaries.items()
            },
            "per_question": {name: s["per_question"] for name, s in summaries.items()},
        }
        path = Path(args.json)
        try:
            path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            if not args.quiet:
                print(f"\nwrote {path}")
        except OSError as exc:  # read-only checkout, not fatal
            print(f"warning: could not write {path}: {exc}", file=sys.stderr)

    return exit_code


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    configure_logging(args.log_level)
    try:
        return asyncio.run(main_async(args))
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
