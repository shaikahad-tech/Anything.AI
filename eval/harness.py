"""
Offline evaluation harness for the Rabbit Hole Mapper hybrid retriever.

Everything here runs with **no network, no API keys and no databases**. The
harness supplies in-memory implementations of the exact protocols that
``api/app/services/retrieval.py`` declares:

    VectorStore.search(vector, *, rabbit_hole_id, limit, score_threshold)
    GraphStore.lexical_claims(rabbit_hole_id, query, limit)
    GraphStore.expand_claims(claim_ids, rabbit_hole_id, per_seed)
    embedder.embed_query(text) -> list[float]

Two deliberate design choices make the evaluation honest rather than circular:

* **The lexical arm is a real BM25 index**, not a stub that returns the answer.
  Lucene (which backs the Neo4j full-text index the production code queries)
  ranks with BM25, so a BM25 index over the golden corpus is a faithful
  stand-in: it matches on exact terms and misses paraphrases.
* **The dense arm is an LSA surrogate, not a bag-of-words hash.** The previous
  dense arm hashed the query's own tokens (plus character trigrams) into a
  vector, so its cosine similarity was a monotone function of term overlap —
  a second copy of the lexical arm wearing a vector, which is why the old
  evaluation could not tell the two arms apart, and why a term-overlap sort
  scored as well as the "hybrid" pipeline. It is replaced by a latent semantic
  space fitted over the corpus (tf-idf -> truncated SVD), where a query term
  that never occurs in a claim still moves it if that term co-occurs with the
  claim's terms elsewhere in the corpus. Neither arm is a lookup table keyed on
  the golden set, and no arm sees the questions.

  **The dense arm is still a surrogate, not a trained encoder.** It has no
  world knowledge and no synonymy beyond co-occurrence in a small corpus. Any
  claim this repository makes about "dense retrieval quality" is a claim about
  this surrogate; it is unproven for a production embedding model, and the
  report says so.

Ablations are applied the same way the production code would be toggled: by
withholding an arm's rows (lexical, graph) or by neutering the rerank step
through the module-level ``rerank`` hook that ``ClaimRetriever.retrieve`` calls.
No production file is edited.

Public API
----------
``load_corpus()`` / ``load_qa()``      golden data
``GoldenCorpus``                        indexes + protocol implementations
``RetrievalConfig``                     ablation switches
``build_retriever(config)``             context manager yielding a real ClaimRetriever
``DeterministicChatClient``             stubbed LLM with a fixed citation policy
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import re
import sys
import types
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EVAL_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVAL_DIR.parent
GOLDEN_DIR = EVAL_DIR / "golden"

# ``REFUSAL_MARKERS`` is owned by metrics.py so the refusal definition has one
# home. Import it flat (script mode) or relative (package mode).
try:  # pragma: no cover - import plumbing
    from .metrics import REFUSAL_MARKERS
except ImportError:  # pragma: no cover - import plumbing
    from metrics import REFUSAL_MARKERS


# ---------------------------------------------------------------------------
# Import plumbing: locate the real production modules
# ---------------------------------------------------------------------------


def _ensure_structlog() -> None:
    """Supply a null structlog if the logging dependency is absent.

    ``retrieval.py`` imports structlog at module scope. Rather than force a pip
    install to run an evaluation, fall back to a no-op logger. Production still
    gets the real package.
    """
    try:
        import structlog  # noqa: F401
    except ImportError:
        shim = types.ModuleType("structlog")

        class _NullLogger:
            def __getattr__(self, _name: str) -> Any:
                return lambda *a, **k: None

        shim.get_logger = lambda *a, **k: _NullLogger()  # type: ignore[attr-defined]
        sys.modules["structlog"] = shim


def _bootstrap_paths() -> None:
    for path in (
        EVAL_DIR,
        REPO_ROOT / "api",
        REPO_ROOT / "packages" / "shared-types",
        REPO_ROOT / "packages" / "llm-client",
        REPO_ROOT / "packages" / "llm-prompts",
    ):
        if path.is_dir() and str(path) not in sys.path:
            sys.path.insert(0, str(path))


_bootstrap_paths()
_ensure_structlog()

try:
    from app.services import retrieval as _retrieval_module
    from app.services.retrieval import ClaimRetriever
except ImportError as exc:  # pragma: no cover - depends on checkout layout
    raise RuntimeError(
        "The evaluation harness could not import api/app/services/retrieval.py. "
        "eval/ must sit at the repository root, next to api/ and packages/. "
        f"Looked in {REPO_ROOT}. Original error: {exc}"
    ) from exc


# ---------------------------------------------------------------------------
# Text normalisation: one canonicaliser shared by BM25, the embedder and the
# rerank-overlap signal, so the arms differ in ranking strategy rather than in
# tokenisation luck.
# ---------------------------------------------------------------------------

_WORD_RE = re.compile(r"[a-z0-9]+")

STOPWORDS = frozenset(
    [
        "a",
        "an",
        "the",
        "of",
        "to",
        "in",
        "on",
        "for",
        "and",
        "or",
        "but",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "that",
        "this",
        "these",
        "those",
        "it",
        "its",
        "as",
        "at",
        "by",
        "from",
        "with",
        "without",
        "into",
        "over",
        "under",
        "than",
        "then",
        "there",
        "their",
        "they",
        "we",
        "you",
        "your",
        "i",
        "he",
        "she",
        "his",
        "her",
        "not",
        "no",
        "do",
        "does",
        "did",
        "done",
        "have",
        "has",
        "had",
        "which",
        "who",
        "whom",
        "what",
        "when",
        "where",
        "why",
        "how",
        "all",
        "any",
        "both",
        "each",
        "few",
        "more",
        "most",
        "other",
        "some",
        "such",
        "only",
        "own",
        "same",
        "so",
        "too",
        "very",
        "can",
        "will",
        "just",
        "should",
        "now",
        "about",
        "after",
        "before",
        "between",
        "during",
        "if",
        "while",
        "because",
        "also",
        "may",
        "might",
        "must",
        "shall",
        "us",
        "our",
        "out",
        "up",
        "down",
        "off",
        "again",
        "further",
        "once",
        "here",
        "very",
        "s",
        "t",
        "don",
    ]
)

_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("ations", ""),
    ("ation", ""),
    ("ingly", ""),
    ("ings", ""),
    ("ing", ""),
    ("ies", "y"),
    ("ied", "y"),
    ("edly", ""),
    ("ed", ""),
    ("ly", ""),
    ("es", ""),
    ("s", ""),
)


def canon(word: str) -> str:
    """Crude deterministic stemmer. Empty string means 'drop this token'."""
    w = word.lower()
    if len(w) < 3 or w in STOPWORDS:
        return ""
    for suffix, replacement in _SUFFIXES:
        if w.endswith(suffix) and len(w) - len(suffix) >= 3:
            w = w[: -len(suffix)] + replacement
            break
    if len(w) > 4 and w.endswith("e"):
        w = w[:-1]
    return w


def terms(text: str) -> list[str]:
    """Canonicalised content terms of ``text``, in order, with repeats."""
    out: list[str] = []
    for raw in _WORD_RE.findall(text.lower()):
        c = canon(raw)
        if c:
            out.append(c)
    return out


def term_set(text: str) -> set[str]:
    return set(terms(text))


# ---------------------------------------------------------------------------
# Lexical arm: BM25 (what Lucene does behind the Neo4j full-text index)
# ---------------------------------------------------------------------------


class BM25Index:
    """Classic BM25 over a fixed document set, with idf from that set.

    Deterministic, no dependencies. ``k1``/``b`` are Lucene's defaults.
    """

    def __init__(self, docs: dict[str, str], *, k1: float = 1.2, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self.doc_ids = list(docs)
        self._tf: dict[str, dict[str, int]] = {}
        self._len: dict[str, int] = {}
        for doc_id, text in docs.items():
            counts: dict[str, int] = {}
            toks = terms(text)
            for tok in toks:
                counts[tok] = counts.get(tok, 0) + 1
            self._tf[doc_id] = counts
            self._len[doc_id] = len(toks)
        self._n = len(self.doc_ids) or 1
        self._avgdl = (sum(self._len.values()) / self._n) if self._n else 0.0
        df: dict[str, int] = {}
        for counts in self._tf.values():
            for tok in counts:
                df[tok] = df.get(tok, 0) + 1
        self._df = df

    def _idf(self, tok: str) -> float:
        df = self._df.get(tok, 0)
        return math.log(1.0 + (self._n - df + 0.5) / (df + 0.5))

    def search(self, query: str, limit: int) -> list[tuple[str, float]]:
        q_tokens = [t for t in terms(query)]
        if not q_tokens:
            return []
        scores: dict[str, float] = {}
        for doc_id in self.doc_ids:
            counts = self._tf[doc_id]
            dl = self._len[doc_id] or 1
            total = 0.0
            for tok in q_tokens:
                tf = counts.get(tok, 0)
                if not tf:
                    continue
                denom = tf + self.k1 * (1.0 - self.b + self.b * dl / (self._avgdl or 1.0))
                total += self._idf(tok) * (tf * (self.k1 + 1.0)) / denom
            if total > 0.0:
                scores[doc_id] = total
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        return ranked[:limit]


# ---------------------------------------------------------------------------
# Dense arm: LSA surrogate over the corpus (NOT a bag-of-words hash)
# ---------------------------------------------------------------------------

#: Latent dimensions retained by the SVD. Fixed before the metric table was
#: measured and not tuned per question; 64 of a ~1100-term vocabulary keeps most
#: of the variance without collapsing distinct topics onto each other.
EMBED_DIM = 64


class LsaEmbedder:
    """A latent semantic space fitted over the corpus, used as an embedding stand-in.

    Fit: term-document tf-idf matrix over the golden claims, rows L2-normalised,
    truncated SVD to ``dim`` components. Every claim and every query is then a
    point in that latent space, compared by cosine.

    Why this is not term overlap: a query term that appears in *no* claim still
    moves a claim's vector if that term co-occurs with the claim's terms in
    other claims — the projection mixes co-occurring terms into shared
    dimensions. That is what lets this arm surface a claim the question shares
    almost no vocabulary with, which a hash of the query's own tokens
    structurally cannot do.

    Why it is still only a surrogate: it is fit on 65 short documents. It knows
    nothing beyond their co-occurrence statistics, so it cannot be trusted as a
    proxy for a trained encoder. Deterministic: fixed corpus, fixed vectors.
    """

    def __init__(self, dim: int = EMBED_DIM) -> None:
        self.dim = dim
        self.calls: list[str] = []
        self._vocab: dict[str, int] = {}
        self._idf: list[float] = []
        self._components: Any = None  # (dim, vocab) float array

    # -- fitting ---------------------------------------------------------
    @classmethod
    def fit(cls, documents: dict[str, str], dim: int = EMBED_DIM) -> LsaEmbedder:
        import numpy as np

        embedder = cls(dim=dim)
        tokenised = {key: terms(text) for key, text in documents.items()}
        vocab = sorted({tok for toks in tokenised.values() for tok in toks})
        embedder._vocab = {tok: i for i, tok in enumerate(vocab)}

        n_docs = len(tokenised) or 1
        df = [0] * len(vocab)
        for toks in tokenised.values():
            for tok in set(toks):
                df[embedder._vocab[tok]] += 1
        embedder._idf = [math.log((1.0 + n_docs) / (1.0 + d)) + 1.0 for d in df]

        matrix = np.zeros((max(len(tokenised), 1), len(vocab)), dtype=float)
        for row, toks in enumerate(tokenised.values()):
            matrix[row] = embedder._tfidf(toks)
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        matrix = matrix / np.where(norms == 0.0, 1.0, norms)

        # Truncated SVD. Fewer documents than dimensions is normal here.
        _u, _s, vt = np.linalg.svd(matrix, full_matrices=False)
        k = min(dim, vt.shape[0])
        components = vt[:k].copy()
        # Canonical sign: the largest-magnitude weight of each component is
        # positive, so the decomposition does not depend on the LAPACK build.
        for row in range(components.shape[0]):
            pivot = int(np.argmax(np.abs(components[row])))
            if components[row, pivot] < 0:
                components[row] = -components[row]
        embedder._components = components
        return embedder

    # -- encoding --------------------------------------------------------
    def _tfidf(self, toks: list[str]) -> Any:
        import numpy as np

        vector = np.zeros(len(self._vocab), dtype=float)
        if not toks:
            return vector
        counts: dict[str, int] = {}
        for tok in toks:
            counts[tok] = counts.get(tok, 0) + 1
        length = float(len(toks))
        for tok, count in counts.items():
            index = self._vocab.get(tok)
            if index is None:
                continue
            vector[index] = (count / length) * self._idf[index]
        return vector

    def embed(self, text: str) -> list[float]:
        import numpy as np

        if self._components is None:  # pragma: no cover - always fitted
            raise RuntimeError("LsaEmbedder must be fitted before use")
        projected = self._tfidf(terms(text)) @ self._components.T
        norm = float(np.linalg.norm(projected))
        if norm == 0.0:
            return [0.0] * int(self._components.shape[0])
        return [float(v) / norm for v in projected]

    async def embed_query(self, text: str) -> list[float]:
        self.calls.append(text)
        return self.embed(text)

    async def embed_one(self, text: str) -> list[float]:  # compat shim
        return await self.embed_query(text)


def cosine(a: list[float], b: list[float]) -> float:
    return float(sum(x * y for x, y in zip(a, b, strict=False)))


# ---------------------------------------------------------------------------
# Golden corpus + protocol implementations
# ---------------------------------------------------------------------------


def load_corpus(path: Path | None = None) -> list[dict[str, Any]]:
    p = path or GOLDEN_DIR / "corpus.jsonl"
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_qa(path: Path | None = None) -> list[dict[str, Any]]:
    p = path or GOLDEN_DIR / "qa.jsonl"
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


RH_NAMESPACE = uuid.UUID("6f1d1f0a-1c4b-4b1e-9f2e-2b6b2c1a0001")


def hole_uuid(slug: str) -> uuid.UUID:
    """Deterministic UUID for a golden rabbit-hole slug.

    Production rabbit holes are UUIDs (``ChatRequest.rabbit_hole_id`` is typed
    as one, and ``RAGService`` derives its store key from it), so the harness
    maps each readable slug in the golden files onto a stable UUID. Same slug,
    same UUID, every run — and the golden files stay human-readable.
    """
    return uuid.uuid5(RH_NAMESPACE, slug)


def source_uuid(slug: str) -> uuid.UUID:
    """Stable UUID for a golden source slug (production source IDs are UUIDs)."""
    return uuid.uuid5(RH_NAMESPACE, "source:" + slug)


def _payload(claim: dict[str, Any]) -> dict[str, Any]:
    """Exactly the payload shape the production stores return."""
    return {
        "claim_id": claim["claim_id"],
        "text": claim["text"],
        "source_id": str(source_uuid(claim["source_id"])),
        "source_url": claim["source_url"],
        "source_title": claim["source_title"],
        "source_type": claim["source_type"],
        "credibility_score": claim["credibility_score"],
        "confidence": claim["confidence"],
        "published_at": claim["published_at"],
    }


class GoldenCorpus:
    """In-memory stand-in for Qdrant + Neo4j over the golden claims."""

    def __init__(self, claims: list[dict[str, Any]] | None = None) -> None:
        self.claims = claims if claims is not None else load_corpus()
        self.by_id = {c["claim_id"]: c for c in self.claims}
        self.by_hole: dict[str, list[dict[str, Any]]] = {}
        self.slug_by_hole: dict[str, str] = {}
        for claim in self.claims:
            key = str(hole_uuid(claim["rabbit_hole_id"]))
            self.slug_by_hole[key] = claim["rabbit_hole_id"]
            self.by_hole.setdefault(key, []).append(claim)
        # The dense arm is fitted on the claims only — never on the questions,
        # so the latent space cannot encode the golden set it is scored on.
        self.embedder = LsaEmbedder.fit({c["claim_id"]: c["text"] for c in self.claims})
        self._vectors = {c["claim_id"]: self.embedder.embed(c["text"]) for c in self.claims}
        self._bm25 = {
            hole: BM25Index({c["claim_id"]: c["text"] for c in claims_in_hole})
            for hole, claims_in_hole in self.by_hole.items()
        }

    # -- VectorStore ----------------------------------------------------
    def payload(self, claim: dict[str, Any]) -> dict[str, Any]:
        """The store payload for one golden claim (used by the baselines too)."""
        return _payload(claim)

    async def search(
        self,
        vector: list[float],
        *,
        rabbit_hole_id: str,
        limit: int,
        score_threshold: float | None = None,
    ) -> list[tuple[dict[str, Any], float]]:
        scored: list[tuple[dict[str, Any], float]] = []
        for claim in self.by_hole.get(rabbit_hole_id, []):
            score = cosine(vector, self._vectors[claim["claim_id"]])
            if score_threshold is not None and score < score_threshold:
                continue
            scored.append((_payload(claim), score))
        scored.sort(key=lambda row: (-row[1], row[0]["claim_id"]))
        return scored[:limit]

    # -- GraphStore -----------------------------------------------------
    async def lexical_claims(
        self, rabbit_hole_id: str, query: str, limit: int
    ) -> list[dict[str, Any]]:
        index = self._bm25.get(rabbit_hole_id)
        if index is None:
            return []
        rows: list[dict[str, Any]] = []
        for claim_id, score in index.search(query, limit):
            payload = _payload(self.by_id[claim_id])
            payload["score"] = score
            rows.append(payload)
        return rows

    async def expand_claims(
        self, claim_ids: list[str], rabbit_hole_id: str, per_seed: int
    ) -> list[dict[str, Any]]:
        if not claim_ids:
            return []
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        budget = per_seed * max(len(claim_ids), 1)
        for seed_id in claim_ids:
            seed = self.by_id.get(seed_id)
            if seed is None or str(hole_uuid(seed["rabbit_hole_id"])) != rabbit_hole_id:
                continue
            neighbours: list[tuple[str, float]] = []
            edges = seed.get("edges") or {}
            for kind in ("contradicts", "supports"):
                for edge in edges.get(kind, []):
                    neighbours.append((edge["claim_id"], float(edge["confidence"])))
            neighbours.sort(key=lambda kv: (-kv[1], kv[0]))
            taken = 0
            for neighbour_id, confidence in neighbours:
                if taken >= per_seed or len(out) >= budget:
                    break
                if neighbour_id in seen or neighbour_id in claim_ids:
                    continue
                claim = self.by_id.get(neighbour_id)
                if claim is None or str(hole_uuid(claim["rabbit_hole_id"])) != rabbit_hole_id:
                    continue
                payload = _payload(claim)
                payload["graph_score"] = confidence
                out.append(payload)
                seen.add(neighbour_id)
                taken += 1
        return out


# ---------------------------------------------------------------------------
# Ablation switches
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RetrievalConfig:
    """Which arms of the hybrid pipeline are switched on."""

    name: str
    use_lexical: bool = True
    use_graph: bool = True
    use_rerank: bool = True

    @property
    def is_ablation(self) -> bool:
        return not (self.use_lexical and self.use_graph and self.use_rerank)


FULL_HYBRID = RetrievalConfig("full-hybrid")
NO_LEXICAL = RetrievalConfig("no-lexical", use_lexical=False)
NO_GRAPH = RetrievalConfig("no-graph", use_graph=False)
NO_RERANK = RetrievalConfig("no-rerank", use_rerank=False)

CONFIGS: dict[str, RetrievalConfig] = {
    "full-hybrid": FULL_HYBRID,
    "no-lexical": NO_LEXICAL,
    "no-graph": NO_GRAPH,
    "no-rerank": NO_RERANK,
}


class _AblatedGraphStore:
    """Pass-through graph store with one arm's rows withheld."""

    def __init__(self, inner: GoldenCorpus, *, lexical: bool, graph: bool) -> None:
        self._inner = inner
        self._lexical = lexical
        self._graph = graph

    async def lexical_claims(
        self, rabbit_hole_id: str, query: str, limit: int
    ) -> list[dict[str, Any]]:
        if not self._lexical:
            return []
        return await self._inner.lexical_claims(rabbit_hole_id, query, limit)

    async def expand_claims(
        self, claim_ids: list[str], rabbit_hole_id: str, per_seed: int
    ) -> list[dict[str, Any]]:
        if not self._graph:
            return []
        return await self._inner.expand_claims(claim_ids, rabbit_hole_id, per_seed)


def _identity_rerank(claims: list[Any], query: str) -> list[Any]:
    """Stand-in for ``retrieval.rerank`` in the --no-rerank ablation."""
    del query
    return sorted(claims, key=lambda c: c.fused_score, reverse=True)


@contextlib.contextmanager
def build_retriever(
    config: RetrievalConfig = FULL_HYBRID,
    *,
    corpus: GoldenCorpus | None = None,
    context_budget_tokens: int = 6000,
) -> Iterator[tuple[ClaimRetriever, GoldenCorpus]]:
    """Yield a real ``ClaimRetriever`` wired to in-memory stores.

    ``--no-rerank`` is implemented by swapping the module-level ``rerank``
    symbol that ``ClaimRetriever.retrieve`` resolves at call time, then
    restoring it on exit. That keeps the production file untouched.
    """
    corpus = corpus or GoldenCorpus()
    original_rerank = _retrieval_module.rerank
    if not config.use_rerank:
        _retrieval_module.rerank = _identity_rerank
    try:
        yield _wire(corpus, config, context_budget_tokens), corpus
    finally:
        _retrieval_module.rerank = original_rerank


def _wire(
    corpus: GoldenCorpus, config: RetrievalConfig, context_budget_tokens: int
) -> ClaimRetriever:
    """Build the retriever: dense from the corpus, graph through the ablator."""
    return ClaimRetriever(
        corpus,
        _AblatedGraphStore(corpus, lexical=config.use_lexical, graph=config.use_graph),
        corpus.embedder,
        context_budget_tokens=context_budget_tokens,
    )


def make_retriever(
    config: RetrievalConfig = FULL_HYBRID,
) -> tuple[ClaimRetriever, GoldenCorpus]:
    """Non-context-manager variant, for one-shot use.

    The ``--no-rerank`` patch stays installed for the process lifetime; use
    ``build_retriever`` when several configurations run in one process.
    """
    corpus = GoldenCorpus()
    if not config.use_rerank:
        _retrieval_module.rerank = _identity_rerank
    return _wire(corpus, config, 6000), corpus


# ---------------------------------------------------------------------------
# Stubbed chat client
# ---------------------------------------------------------------------------

EVIDENCE_BLOCK_RE = re.compile(
    r"\[claim:([^\]\s]+)\]\s*\n\s*Claim:\s*(.*?)(?=\n\s*Source:|\Z)", re.DOTALL
)

#: The stub treats the evidence as *supporting* the question when some single
#: retrieved claim either shares at least ``MIN_SUPPORT_TERMS`` content terms
#: with the question, or sits at least ``REFUSAL_SIMILARITY_FLOOR`` cosine away
#: from it in the dense arm's latent space. Otherwise it refuses.
#:
#: Why a two-part rule: a purely lexical rule is miscalibrated for a golden set
#: whose questions are paraphrases (it refuses half of the answerable ones,
#: because a paraphrase is *defined* by not reusing the target's words), and a
#: purely semantic rule is too permissive (an unanswerable question inside the
#: same rabbit hole is topically close to its neighbours by construction).
#:
#: Calibrated once against the full-hybrid run and then held fixed across every
#: ablation and the control, so the citation metrics measure retrieval, not the
#: stub's mood. The residual error is real and is why refusal metrics are
#: reported but not gated — see ``REPORTED_ONLY`` in run_eval.py.
MIN_SUPPORT_TERMS = 2
REFUSAL_SIMILARITY_FLOOR = 0.70

MAX_CITATIONS = 2


def _stable_bucket(text: str, modulo: int = 10) -> int:
    digest = hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") % modulo


@dataclass
class StubCompletion:
    text: str
    cost_usd: float = 0.0


class DeterministicChatClient:
    """A deterministic stand-in for the LLM, with a fixed, documented policy.

    It reads the evidence block that ``RAGService`` built, so it can only cite
    IDs that were actually retrieved — exactly like a well-behaved model — and
    then deliberately misbehaves for a stable subset of questions to exercise
    the citation metrics:

    ============ ==========================================================
    bucket       behaviour
    ============ ==========================================================
    0, 1 (20%)   cites the best-overlap evidence claims **plus one invented
                 claim ID** that was never retrieved (hallucinated citation)
    2    (10%)   cites a single evidence claim with zero question overlap
                 (spurious but grounded)
    3    (10%)   answers in prose with **no citation at all** (uncited answer)
    else (60%)   cites up to two best-overlap evidence claims (clean)
    ============ ==========================================================

    Refusal is not random: it fires when no single retrieved claim either
    shares ``MIN_SUPPORT_TERMS`` content terms with the question or sits within
    ``REFUSAL_SIMILARITY_FLOOR`` cosine of it. See the comment on those two
    constants for why the rule is two-part and what it does not do.

    The bucket is a hash of the question text, so it is identical across
    ablations: differences in citation metrics come from retrieval alone.
    """

    name = "deterministic-stub"

    def __init__(self, embedder: Any | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.last_behaviour: str = ""
        # Optional: when supplied, the stub also weighs semantic closeness, the
        # same way a real model would read a paraphrase it cannot string-match.
        self._embedder = embedder

    def _similarity(self, question: str, text: str) -> float:
        if self._embedder is None:
            return 0.0
        return cosine(self._embedder.embed(question), self._embedder.embed(text))

    async def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, str]],
        model: str = "",
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> StubCompletion:
        del system, model, max_tokens, temperature
        prompt = messages[-1]["content"] if messages else ""
        question = ""
        for line in prompt.splitlines():
            if line.startswith("Question:"):
                question = line[len("Question:") :].strip()
                break
        evidence = [
            (m.group(1), " ".join(m.group(2).split())) for m in EVIDENCE_BLOCK_RE.finditer(prompt)
        ]
        self.calls.append({"question": question, "evidence_ids": [e[0] for e in evidence]})
        text, behaviour = self._render(question, evidence)
        self.last_behaviour = behaviour
        return StubCompletion(text=text, cost_usd=0.0)

    # -- policy ---------------------------------------------------------
    def _render(self, question: str, evidence: list[tuple[str, str]]) -> tuple[str, str]:
        q_terms = term_set(question)
        if not evidence:
            return _refusal(question), "refuse-no-evidence"

        scored: list[tuple[int, float, str, str]] = []
        for claim_id, text in evidence:
            overlap = len(q_terms & term_set(text))
            similarity = self._similarity(question, text)
            scored.append((overlap, similarity, claim_id, text))
        # Best first: most shared terms, then closest in the latent space.
        scored.sort(key=lambda row: (-row[0], -row[1], row[2]))

        # Does any single retrieved claim actually address the question? A
        # claim that does not is not something a careful answerer cites, so the
        # same test decides both whether to answer and what to cite.
        supporting = [
            (cid, text)
            for overlap, similarity, cid, text in scored
            if overlap >= MIN_SUPPORT_TERMS or similarity >= REFUSAL_SIMILARITY_FLOOR
        ][:MAX_CITATIONS]
        if not supporting:
            return _refusal(question), "refuse-unsupported"

        bucket = _stable_bucket(question)

        if bucket in (0, 1):
            body = "\n".join(f"- {text} [claim:{cid}]" for cid, text in supporting)
            invented = f"claim-{_stable_bucket(question, 10_000):04x}"
            answer = (
                "Here is what the evidence shows:\n"
                f"{body}\n"
                f"A further corroborating study supports this [claim:{invented}]."
            )
            return answer, "hallucinated-citation"

        if bucket == 2:
            spurious = next(
                ((cid, text) for overlap, _s, cid, text in scored if overlap == 0),
                None,
            )
            if spurious is not None:
                cid, text = spurious
                answer = f"The evidence indicates the following.\n- {text} [claim:{cid}]"
                return answer, "spurious-citation"
            bucket = 4  # fall through to the clean path

        if bucket == 3:
            body = "\n".join(f"- {text}" for _cid, text in supporting)
            answer = (
                "Here is what the evidence shows:\n"
                f"{body}\n"
                "(No claim identifiers were cited for these statements.)"
            )
            return answer, "uncited-answer"

        body = "\n".join(f"- {text} [claim:{cid}]" for cid, text in supporting)
        answer = f"Based on the retrieved evidence:\n{body}"
        return answer, "clean"


def _refusal(question: str) -> str:
    del question
    return (
        "The evidence in this rabbit hole does not cover this. "
        "I cannot answer that question from the retrieved claims."
    )


def is_refusal(answer: str) -> bool:
    """True when an answer declines to answer. Delegates to the shared markers."""
    lowered = answer.lower()
    return any(marker in lowered for marker in REFUSAL_MARKERS)


__all__ = [
    "CONFIGS",
    "FULL_HYBRID",
    "MIN_SUPPORT_TERMS",
    "NO_GRAPH",
    "NO_LEXICAL",
    "NO_RERANK",
    "REFUSAL_SIMILARITY_FLOOR",
    "BM25Index",
    "DeterministicChatClient",
    "GoldenCorpus",
    "LsaEmbedder",
    "RetrievalConfig",
    "StubCompletion",
    "build_retriever",
    "canon",
    "cosine",
    "hole_uuid",
    "is_refusal",
    "load_corpus",
    "load_qa",
    "make_retriever",
    "source_uuid",
    "term_set",
    "terms",
]
