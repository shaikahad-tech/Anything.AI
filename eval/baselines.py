"""
Trivial baselines — the negative control for the retrieval evaluation.

The audit that produced ``eval/REPORT.md``'s "Known problems" section showed
that a *term-overlap sort* beat the shipped hybrid pipeline on the old golden
set: it scored recall@1 0.8462 against the pipeline's 0.7564 and cleared every
release floor. That is not a statement about the ranker; it is a statement about
the questions. If a ranker that reads nothing but "how many of the question's
words appear in this claim" passes the gate, the gate is not evidence.

This module keeps that trivial ranker around **as a control**. ``run_eval.py
--baseline term-overlap`` runs it through exactly the same harness, metrics and
floors as the real pipeline, and *fails the evaluation* if it clears them. A
golden set that a bag of words can pass is a golden set that measures
vocabulary, not retrieval.

What the control can and cannot prove
-------------------------------------
* It proves the golden set is not solvable by raw lexical overlap alone.
* It does not prove the dense arm is a good embedding model (it is a
  surrogate), nor that the absolute scores transfer to production data.

The ranker is deliberately *strong* for a trivial one: it counts every query
token of two or more characters, stopwords included, matched against the claim's
whole-word set. Making the control weak would make the guarantee worthless.
"""

from __future__ import annotations

import re
from typing import Any

# ``harness`` puts api/ and packages/ on sys.path as a side effect of import, so
# it must be imported before any ``app.*`` module.
try:  # pragma: no cover - import plumbing
    from . import harness
except ImportError:  # pragma: no cover - import plumbing
    import harness  # noqa: F401

from app.services.retrieval import RetrievedClaim, _to_claim

#: Name used on the command line and in the results JSON.
TERM_OVERLAP = "term-overlap"

_WORD_RE = re.compile(r"[a-z0-9]+")


def _raw_terms(text: str) -> list[str]:
    """Every token of two or more characters. No stemming, no stopword list.

    Deliberately naive: this is the ranker a reader would write in five lines,
    and it is the ranker the audit used to discredit the old golden set.
    """
    return [t for t in _WORD_RE.findall(text.lower()) if len(t) >= 2]


class TermOverlapRetriever:
    """Rank claims by how many distinct question tokens they contain.

    Implements the same ``retrieve`` surface as ``ClaimRetriever``, so the RAG
    service, the metrics and the gate treat it exactly like the real pipeline.
    No fusion, no graph, no credibility, no rerank: overlap count, then claim id
    for a stable tie-break.
    """

    def __init__(self, corpus: Any, *, limit: int = 10) -> None:
        self._corpus = corpus
        self._limit = limit

    async def retrieve(self, rabbit_hole_id: str, query: str) -> list[RetrievedClaim]:
        query_terms = set(_raw_terms(query))
        scored: list[tuple[int, str, dict[str, Any]]] = []
        for claim in self._corpus.by_hole.get(rabbit_hole_id, []):
            text_terms = set(_raw_terms(str(claim.get("text", ""))))
            overlap = len(query_terms & text_terms)
            if overlap == 0:
                continue
            scored.append((overlap, claim["claim_id"], claim))
        scored.sort(key=lambda row: (-row[0], row[1]))

        out: list[RetrievedClaim] = []
        for overlap, _cid, claim in scored[: self._limit]:
            parsed = _to_claim(self._corpus.payload(claim))
            if parsed is None:  # pragma: no cover - golden data always has an id
                continue
            parsed.lexical_score = float(overlap)
            parsed.found_by = ["term-overlap"]
            out.append(parsed)
        return out


#: Registry of trivial baselines, keyed by the ``--baseline`` value.
BASELINES: dict[str, type[TermOverlapRetriever]] = {TERM_OVERLAP: TermOverlapRetriever}


def build_baseline(name: str, corpus: Any) -> TermOverlapRetriever:
    try:
        factory = BASELINES[name]
    except KeyError:  # pragma: no cover - argparse restricts the value
        raise SystemExit(f"unknown baseline {name!r}; known: {sorted(BASELINES)}") from None
    return factory(corpus)


__all__ = [
    "BASELINES",
    "TERM_OVERLAP",
    "TermOverlapRetriever",
    "build_baseline",
]
