"""
Retrieval and answer-quality metrics for Rabbit Hole Mapper.

Every function here is **pure**: same inputs, same output, no I/O, no globals,
no network. Each is unit-tested in ``eval/tests/test_metrics.py``.

Vocabulary used throughout
--------------------------
``retrieved``  The ranked claim IDs the retriever returned, best first.
``relevant``   The ground-truth claim IDs for the question (golden set).
``cited``      The claim IDs the answer actually cited, after the production
               citation verifier parsed ``[claim:<id>]`` markers.
``k``          A cut-off. "At k" means "looking only at the first k results".

Conventions, stated once so they are not reinvented per call site
---------------------------------------------------------------
* Ranking metrics are defined only for **answerable** questions. Passing an
  empty ``relevant`` set raises ``ValueError`` rather than silently scoring a
  question that has no right answer.
* Citation metrics are computed over **answers only** — a refusal is scored by
  ``refusal_accuracy`` and is excluded from citation scoring, because "cited
  nothing while declining" is correct behaviour, not a citation failure.
* An answer that responds to an answerable question but cites nothing scores
  0.0 on both citation precision and groundedness. It has no grounded support;
  hiding that behind a vacuous 1.0 would flatter the system.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence

__all__ = [
    "RECALL_KS",
    "REFUSAL_MARKERS",
    "average",
    "citation_precision",
    "citation_recall",
    "false_refusal_rate",
    "groundedness",
    "is_refusal",
    "mean_reciprocal_rank",
    "ndcg_at_k",
    "precision_at_k",
    "recall_at_k",
    "recall_at_ks",
    "refusal_accuracy",
]

#: Recall cut-offs the report quotes.
RECALL_KS: tuple[int, ...] = (1, 3, 5, 10)

#: Substrings that mark an answer as a refusal. Matched case-insensitively.
#: The production prompt explicitly blesses "the evidence does not cover this",
#: so that phrase and its close variants are the canonical refusal language.
REFUSAL_MARKERS: tuple[str, ...] = (
    "does not contain evidence",
    "does not cover this",
    "evidence does not cover",
    "cannot answer that question",
    "no evidence in this rabbit hole",
)


def _dedupe(ids: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for cid in ids:
        if cid not in seen:
            seen.add(cid)
            out.append(cid)
    return out


def average(values: Sequence[float]) -> float:
    """Arithmetic mean. Returns 0.0 for an empty sequence.

    Range: [0.0, 1.0] when the inputs are metric values. Used to macro-average
    a metric across questions, so every question carries equal weight
    regardless of how many claims it has.
    """
    if not values:
        return 0.0
    return float(sum(values)) / len(values)


# ---------------------------------------------------------------------------
# Ranking metrics
# ---------------------------------------------------------------------------


def recall_at_k(retrieved: Sequence[str], relevant: Iterable[str], k: int) -> float:
    """Fraction of the relevant claims that appear in the top ``k`` results.

    Measures *coverage*: did retrieval find the evidence at all? It ignores
    where in the top-k each relevant claim sits, so a claim at rank 1 and a
    claim at rank k count the same.

    Range: [0.0, 1.0]. 1.0 means every relevant claim was retrieved within the
    cut-off. 0.0 means none were. Raises ``ValueError`` if ``relevant`` is
    empty, or if ``k < 1``.
    """
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}")
    gold = _dedupe(relevant)
    if not gold:
        raise ValueError("recall_at_k is undefined for an empty relevant set")
    top = set(_dedupe(retrieved)[:k])
    hits = sum(1 for cid in gold if cid in top)
    return hits / len(gold)


def recall_at_ks(
    retrieved: Sequence[str], relevant: Iterable[str], ks: Sequence[int] = RECALL_KS
) -> dict[int, float]:
    """``recall_at_k`` for several cut-offs at once.

    Range: each value in [0.0, 1.0]; the values are non-decreasing in ``k``.
    """
    gold = list(relevant)
    return {k: recall_at_k(retrieved, gold, k) for k in ks}


def precision_at_k(retrieved: Sequence[str], relevant: Iterable[str], k: int) -> float:
    """Fraction of the top ``k`` results that are relevant.

    The precision counterpart to recall: how much of the context window is
    useful. Reported for diagnosis; the report's headline numbers use recall
    plus MRR/nDCG, because the golden relevant sets are deliberately
    non-exhaustive (a relevant claim the author did not list is not an error).

    Range: [0.0, 1.0]. 0.0 when nothing is retrieved. Raises ``ValueError`` if
    ``k < 1`` or ``relevant`` is empty.
    """
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}")
    gold = set(_dedupe(relevant))
    if not gold:
        raise ValueError("precision_at_k is undefined for an empty relevant set")
    top = _dedupe(retrieved)[:k]
    if not top:
        return 0.0
    return sum(1 for cid in top if cid in gold) / len(top)


def mean_reciprocal_rank(retrieved: Sequence[str], relevant: Iterable[str]) -> float:
    """Reciprocal rank of the **first** relevant claim in the ranking.

    Measures how far the user (or the model) has to read before hitting usable
    evidence. Unlike recall it is sensitive to ordering, and unlike nDCG it only
    cares about the single best hit — which is the right shape for a product
    where the answer prompt sees the top few claims first.

    Range: (0.0, 1.0] when at least one relevant claim is retrieved, 0.0 when
    none is. 1.0 means the first result was relevant. Raises ``ValueError`` if
    ``relevant`` is empty.
    """
    gold = set(_dedupe(relevant))
    if not gold:
        raise ValueError("mean_reciprocal_rank is undefined for an empty relevant set")
    for rank, cid in enumerate(_dedupe(retrieved), start=1):
        if cid in gold:
            return 1.0 / rank
    return 0.0


def ndcg_at_k(
    retrieved: Sequence[str],
    relevant: Iterable[str],
    k: int = 10,
    gains: dict[str, float] | None = None,
) -> float:
    """Normalised Discounted Cumulative Gain over the top ``k`` results.

    Rewards putting relevant claims *early* and penalises relevant claims that
    arrive late, with a logarithmic discount. With ``gains=None`` relevance is
    binary (a relevant claim scores 1.0); pass ``gains`` to grade claims
    (e.g. 1.0 for a directly supporting claim, 0.5 for a corroborating one).

    The ideal DCG is computed from the golden set itself, so a perfect ranking
    scores exactly 1.0 regardless of how many relevant claims exist.

    Range: [0.0, 1.0]. Raises ``ValueError`` if ``k < 1`` or ``relevant`` is
    empty.
    """
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}")
    gold = _dedupe(relevant)
    if not gold:
        raise ValueError("ndcg_at_k is undefined for an empty relevant set")

    def gain(cid: str) -> float:
        if gains is not None:
            return float(gains.get(cid, 0.0))
        return 1.0 if cid in gold else 0.0

    top = _dedupe(retrieved)[:k]
    dcg = 0.0
    for i, cid in enumerate(top):
        dcg += gain(cid) / math.log2(i + 2)  # position 1 -> log2(2) = 1
    ideal_gains = sorted((gain(cid) for cid in gold), reverse=True)[:k]
    idcg = 0.0
    for i, g in enumerate(ideal_gains):
        idcg += g / math.log2(i + 2)
    if idcg == 0.0:
        return 0.0
    return dcg / idcg


# ---------------------------------------------------------------------------
# Citation metrics
# ---------------------------------------------------------------------------


def citation_precision(cited: Iterable[str], relevant: Iterable[str]) -> float:
    """Fraction of the answer's citations that point at a relevant claim.

    Measures whether the answer cited the right things: every ``[claim:id]`` it
    emitted is checked against the golden relevant set. This is where a
    grounded-but-off-topic citation is caught — the ID exists, it simply does
    not support the question.

    Range: [0.0, 1.0]. 0.0 when the answer cited nothing (an answer with no
    citations has no citation precision to speak of). Raises ``ValueError`` if
    ``relevant`` is empty.
    """
    gold = set(_dedupe(relevant))
    if not gold:
        raise ValueError("citation_precision is undefined for an empty relevant set")
    cites = _dedupe(cited)
    if not cites:
        return 0.0
    return sum(1 for cid in cites if cid in gold) / len(cites)


def citation_recall(cited: Iterable[str], relevant: Iterable[str]) -> float:
    """Fraction of the relevant claims that the answer actually cited.

    Measures whether the answer used the evidence it was given. An answer can
    have perfect citation precision and still score badly here, by citing one
    relevant claim and ignoring the other side of a disagreement.

    Range: [0.0, 1.0]. Raises ``ValueError`` if ``relevant`` is empty.
    """
    gold = _dedupe(relevant)
    if not gold:
        raise ValueError("citation_recall is undefined for an empty relevant set")
    cites = set(_dedupe(cited))
    return sum(1 for cid in gold if cid in cites) / len(gold)


def groundedness(cited: Iterable[str], retrieved: Iterable[str]) -> float:
    """Fraction of cited IDs that were genuinely in the retrieved set.

    This is the anti-hallucination metric: it does not care whether a cited
    claim is *relevant*, only whether it existed in the context at all. The
    production ``RAGService._verify_citations`` marks such IDs
    ``verified=False``; this metric aggregates that flag. A cited ID that was
    never retrieved was invented.

    Range: [0.0, 1.0]. 1.0 means every citation resolved against the retrieved
    claims. 0.0 means the answer cited nothing, or cited only invented IDs —
    both are ungrounded answers.
    """
    cites = _dedupe(cited)
    if not cites:
        return 0.0
    available = set(_dedupe(retrieved))
    return sum(1 for cid in cites if cid in available) / len(cites)


# ---------------------------------------------------------------------------
# Refusal metrics
# ---------------------------------------------------------------------------


def is_refusal(answer: str, markers: Sequence[str] = REFUSAL_MARKERS) -> bool:
    """True when ``answer`` declines to answer.

    A refusal is detected by the prompt's blessed refusal language (see
    ``REFUSAL_MARKERS``). The production prompt tells the model that "the
    evidence does not cover this" is a good answer, so refusals are lexical
    rather than structural — an empty citation list alone is not a refusal,
    because a model can also fail to cite while answering.

    Range: always a bool.
    """
    lowered = (answer or "").lower()
    return any(marker in lowered for marker in markers)


def refusal_accuracy(outcomes: Sequence[bool]) -> float:
    """Fraction of **unanswerable** questions where the system correctly refused.

    Each element of ``outcomes`` is "did it refuse?" for one unanswerable
    question. A system that answers everything scores 0.0 here even if every
    answer is beautifully cited; a system that refuses everything scores 1.0
    here and collapses on the answerable subset (see ``false_refusal_rate``).

    Range: [0.0, 1.0]. Returns 0.0 for an empty sequence — no unanswerable
    questions means the metric carries no information.
    """
    if not outcomes:
        return 0.0
    return sum(1 for refused in outcomes if refused) / len(outcomes)


def false_refusal_rate(outcomes: Sequence[bool]) -> float:
    """Fraction of **answerable** questions the system wrongly refused.

    The counterweight to ``refusal_accuracy``: a retriever that returns nothing
    makes the system refuse everything, which looks safe on the unanswerable
    subset and useless on the answerable one.

    Range: [0.0, 1.0]. Returns 0.0 for an empty sequence.
    """
    if not outcomes:
        return 0.0
    return sum(1 for refused in outcomes if refused) / len(outcomes)
