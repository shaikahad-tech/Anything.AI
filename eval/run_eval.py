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
    python eval/run_eval.py --k 5
    python eval/run_eval.py --no-lexical        # ablation
    python eval/run_eval.py --no-graph
    python eval/run_eval.py --no-rerank
    python eval/run_eval.py --all               # all four configurations
    python eval/run_eval.py --failures          # per-question failure detail

Exit codes
----------
    0  every gate metric met its floor
    2  at least one gate metric fell below its floor
    1  the harness could not run (missing api/ checkout, bad golden data)

The floors are release gates for the shipped (full-hybrid) configuration. An
ablation is expected to breach them — that is the point of running one — so
ablation rows are gated informationally and do not set the exit code unless
``--strict`` is passed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys
from pathlib import Path
from typing import Any

EVAL_DIR = Path(__file__).resolve().parent
if str(EVAL_DIR) not in sys.path:
    sys.path.insert(0, str(EVAL_DIR))

import harness
import metrics

from app.services.rag import RAGDeps, RAGService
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
            wrapper_class=structlog.make_filtering_bound_logger(numeric),
            logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        )
    except (AttributeError, TypeError, ImportError):  # pragma: no cover - shim
        return


# ---------------------------------------------------------------------------
# Release floors.
#
# Each floor is set below the measured full-hybrid value with a deliberate
# margin, so it catches a regression without failing on run-to-run noise. The
# rationale for each number is in eval/REPORT.md ("Release floors").
# ---------------------------------------------------------------------------

FLOORS: dict[str, float] = {
    "recall@1": 0.40,
    "recall@5": 0.80,
    "recall@10": 0.90,
    "mrr": 0.60,
    "ndcg@10": 0.65,
    "citation_precision": 0.50,
    "citation_recall": 0.70,
    "groundedness": 0.90,
    "refusal_accuracy": 0.80,
}

#: Metrics where *lower* is better, with a ceiling instead of a floor.
CEILINGS: dict[str, float] = {
    "false_refusal_rate": 0.20,
}

#: The metrics that gate the exit code, in report order.
GATE_METRICS: tuple[str, ...] = tuple(FLOORS) + tuple(CEILINGS)


# ---------------------------------------------------------------------------
# Evaluation of one configuration
# ---------------------------------------------------------------------------


async def evaluate_config(
    config: harness.RetrievalConfig,
    corpus: harness.GoldenCorpus,
    qa_rows: list[dict[str, Any]],
    *,
    k: int,
) -> dict[str, Any]:
    """Run every golden question through the pipeline once. Returns raw records."""
    records: list[dict[str, Any]] = []
    diagnostics = {
        "rrf_scores": [],
        "bonus_overlap": [],
        "bonus_credibility": [],
        "bonus_confidence": [],
        "bonus_graph": [],
        "provenance": {},  # "dense+lexical" -> [slots, relevant_slots]
        "lexical_rows": [],
        "lexical_single_term": [],
    }
    with harness.build_retriever(config, corpus=corpus) as (retriever, _corpus):
        chat = harness.DeterministicChatClient()
        service = RAGService(RAGDeps(retriever=retriever, chat=chat))

        for row in qa_rows:
            rh_uuid = harness.hole_uuid(row["rabbit_hole_id"])
            rh_key = str(rh_uuid)
            question = row["question"]

            retrieved = await retriever.retrieve(rh_key, question)
            retrieved_ids = [c.claim_id for c in retrieved]

            response = await service.answer(
                ChatRequest(rabbit_hole_id=rh_uuid, message=question),
                rabbit_hole_id=rh_uuid,
            )
            # Diagnostics are restricted to answerable questions: "relevant" is
            # only defined where a ground-truth answer exists, and mixing in the
            # unanswerable rows would understate every arm's precision.
            if row["answerable"]:
                _accumulate_diagnostics(diagnostics, retrieved, question, row)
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
                    "retrieved": retrieved_ids[:k],
                    "retrieved_full": retrieved_ids,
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


def _accumulate_diagnostics(
    acc: dict[str, Any],
    retrieved: list[Any],
    question: str,
    row: dict[str, Any],
) -> None:
    """Reproduce the rerank arithmetic on the claims that were actually returned.

    The production ``rerank`` mutates ``fused_score`` in place, so the pre-rerank
    RRF value can be recovered by subtracting the bonus it added. Decomposing it
    term by term shows which part of the rerank is doing the work — and whether
    the "small additive nudge" the docstring promises is in fact small.
    """
    relevant = set(row["relevant_claim_ids"])
    # Mirror api/app/services/retrieval.py:rerank() exactly, including its raw
    # tokenisation (every 3+ character token, stopwords included, no stemming).
    # A diagnostic that used a different tokenisation would misattribute the
    # bonus, which is the one thing this diagnostic exists to get right.
    query_terms = {t for t in re.findall(r"[a-z0-9]{3,}", question.lower())}
    for claim in retrieved[:10]:
        bonus_overlap = 0.0
        if query_terms:
            text_terms = set(re.findall(r"[a-z0-9]{3,}", claim.text.lower()))
            if text_terms:
                bonus_overlap = 0.35 * (len(query_terms & text_terms) / len(query_terms))
        bonus_cred = 0.20 * max(0.0, min(1.0, claim.credibility_score or 0.0))
        bonus_conf = 0.15 * max(0.0, min(1.0, claim.confidence or 0.0))
        bonus_graph = 0.10 if "graph" in claim.found_by else 0.0
        bonus = bonus_overlap + bonus_cred + bonus_conf + bonus_graph
        acc["rrf_scores"].append(claim.fused_score - bonus)
        acc["bonus_overlap"].append(bonus_overlap)
        acc["bonus_credibility"].append(bonus_cred)
        acc["bonus_confidence"].append(bonus_conf)
        acc["bonus_graph"].append(bonus_graph)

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
            retrieved = rec["retrieved"]
            for kk in metrics.RECALL_KS:
                buckets[kk].append(metrics.recall_at_k(retrieved, relevant, kk))
            buckets["mrr"].append(metrics.mean_reciprocal_rank(retrieved, relevant))
            buckets["ndcg"].append(metrics.ndcg_at_k(retrieved, relevant, 10))
            answerable_refusals.append(rec["refused"])

            # Citation metrics are scored over *answers*, not refusals.
            if not rec["refused"]:
                cited = rec["cited"]
                cp = metrics.citation_precision(cited, rec["acceptable"])
                cr = metrics.citation_recall(cited, relevant)
                g = metrics.groundedness(cited, rec["retrieved_full"])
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


def print_table(summaries: dict[str, dict[str, Any]]) -> None:
    names = [c for c in CONFIG_ORDER if c in summaries]
    label_w = max(len(label) for _, label in METRIC_ROWS) + 2
    col_w = 14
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


def print_diagnostics(summaries: dict[str, dict[str, Any]]) -> None:
    """Decompose the rerank bonus and the per-arm provenance of the top-10."""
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
        "lexical overlap (0.35*w)": mean(diag["bonus_overlap"]),
        "credibility (0.20*c)": mean(diag["bonus_credibility"]),
        "extractor confidence (0.15*c)": mean(diag["bonus_confidence"]),
        "graph-found (flat +0.10)": mean(diag["bonus_graph"]),
    }
    bonus = sum(parts.values())
    print("\nRerank diagnostics (full-hybrid, top-10 per question)")
    print(f"  mean pre-rerank RRF score      : {rrf:.4f}")
    for label, value in parts.items():
        print(f"  mean {label:<28s}: {value:.4f}")
    print(f"  mean total rerank bonus        : {bonus:.4f}")
    print(
        f"  bonus / RRF magnitude          : {bonus / rrf:.2f}x"
        "   (>1 means rerank overrides fusion)"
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
        help="cut-off for the evaluated context window (citation metrics). "
        "recall@1/3/5/10 and nDCG@10 are always reported at their fixed k. Default 10.",
    )
    p.add_argument("--no-lexical", action="store_true", help="ablate the Neo4j lexical arm")
    p.add_argument("--no-graph", action="store_true", help="ablate graph expansion")
    p.add_argument("--no-rerank", action="store_true", help="ablate the rerank stage")
    p.add_argument(
        "--all",
        action="store_true",
        help="run full-hybrid plus all three ablations and print them side by side",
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
        help="decompose the rerank bonus and show per-arm provenance of the top-10",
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


async def main_async(args: argparse.Namespace) -> int:
    if args.k < 1:
        print("error: --k must be >= 1", file=sys.stderr)
        return 1

    corpus = harness.GoldenCorpus()
    qa_rows = harness.load_qa()

    selected: list[harness.RetrievalConfig] = []
    if args.all:
        selected = [harness.CONFIGS[name] for name in CONFIG_ORDER]
    else:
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
        n_answerable = sum(1 for q in qa_rows if q["answerable"])
        print("Rabbit Hole Mapper — offline RAG evaluation")
        print(
            f"corpus: {len(corpus.claims)} claims / {len(corpus.by_hole)} rabbit holes"
            f" · qa: {len(qa_rows)} questions ({n_answerable} answerable, "
            f"{len(qa_rows) - n_answerable} unanswerable) · k={args.k}"
        )
        print("stores: in-memory fakes (BM25 lexical, feature-hashed dense, graph edges)")
        print("llm: deterministic stub with a fixed citation policy")
        print()

    for config in selected:
        result = await evaluate_config(config, corpus, qa_rows, k=args.k)
        summary = score_records(result)
        summaries[config.name] = summary
        all_records[config.name] = result["records"]

    print_table(summaries)
    print_deltas(summaries)

    # Gate report
    exit_code = 0
    print()
    for name in CONFIG_ORDER:
        if name not in summaries:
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

    # Weakest metric on the shipped configuration
    if "full-hybrid" in summaries:
        base = summaries["full-hybrid"]
        scored = [(key, base[key]) for key, _ in METRIC_ROWS if key != "false_refusal_rate"]
        weakest_key, weakest_value = min(scored, key=lambda kv: kv[1])
        print(f"\nweakest metric on full-hybrid: {weakest_key} = {weakest_value:.4f}")
        print(
            f"answers scored for citation metrics: {base['n_answers_scored']}"
            f"/{base['n_answerable']} answerable questions"
        )

    if args.diagnostics:
        print_diagnostics(summaries)

    if args.failures:
        for name in CONFIG_ORDER:
            if name in summaries:
                print_failures(summaries[name], all_records[name])

    if args.json:
        payload = {
            "k": args.k,
            "corpus": {
                "claims": len(corpus.claims),
                "rabbit_holes": len(corpus.by_hole),
                "questions": len(qa_rows),
            },
            "floors": FLOORS,
            "ceilings": CEILINGS,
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


def _config_name(args: argparse.Namespace) -> str:
    parts = []
    if args.no_lexical:
        parts.append("no-lexical")
    if args.no_graph:
        parts.append("no-graph")
    if args.no_rerank:
        parts.append("no-rerank")
    return "+".join(parts) if parts else "full-hybrid"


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
