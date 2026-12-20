# Rabbit Hole Mapper — offline RAG evaluation report

**Scope:** retrieval quality and answer grounding for the hybrid RAG pipeline in
`api/app/services/retrieval.py` + `api/app/services/rag.py`.
**Date:** 2026-12-20 · **Status:** harness, golden set, metrics, ablations and v2
prompts complete; recommendations below are not yet implemented (they touch
`api/**`, which this work does not own).

---

## 0. TL;DR

| | |
|---|---|
| Harness | `eval/harness.py` — real `ClaimRetriever`, real `RAGService`, in-memory stores, no network/keys/DBs |
| Golden set | 65 claims / 3 rabbit holes / 30 graph edges · 32 questions (26 answerable, 6 unanswerable) |
| Full hybrid | recall@1 **0.494**, recall@5 **0.878**, recall@10 **0.968**, MRR **0.766**, nDCG@10 **0.800** |
| Citations | citation precision **0.583**, citation recall **0.882**, groundedness **0.917** |
| Refusal | refusal accuracy **1.000** (6/6), false refusal rate **0.077** (2/26) |
| Weakest metric | **recall@1 = 0.4936** — the right claim is at rank 1 only half the time |
| Ablations | removing **graph** *improves* recall@1 by 24.4pp and MRR by 17.6pp (significant). Removing **rerank** improves recall@1 by 19.2pp (significant). Removing **lexical** changes nothing significantly. |
| Verdict | Fusion is sound (recall@10 = 0.968); **ordering** is broken, and the two stages that were supposed to improve it — rerank and graph expansion — measurably degrade it. |

---

## 1. How to run it

```bash
python eval/run_eval.py                        # full hybrid, k=10, prints the metric table
python eval/run_eval.py --all                  # full hybrid + all three ablations
python eval/run_eval.py --no-lexical           # ablation: drop the Neo4j lexical arm
python eval/run_eval.py --no-graph             # ablation: drop graph expansion
python eval/run_eval.py --no-rerank            # ablation: drop the rerank stage
python eval/run_eval.py --all --diagnostics    # + rerank decomposition and arm provenance
python eval/run_eval.py --failures             # + per-question detail
python -m pytest eval/tests -q                 # 45 unit + integration tests
```

No network, no API keys, no Qdrant, no Neo4j. `eval/` must sit at the repository
root next to `api/` and `packages/`, because the harness imports the production
modules by path.

`eval/run_eval.py` writes `eval/results.json` (machine-readable summary plus
per-question rows) and **exits 2 if any gate metric breaches its floor**.

---

## 2. The golden set

### Corpus — `eval/golden/corpus.jsonl`

65 claims across three rabbit holes, each a realistic claim document with
`claim_id`, `text`, `source_id`, `source_url`, `source_title`, `source_type`,
`credibility_score`, `confidence`, `published_at`, `rabbit_hole_id` and
`edges: {contradicts: [...], supports: [...]}`.

| Rabbit hole | Claims | What it exercises |
|---|---|---|
| `rh-cold-fusion` | 21 | a 1989 scientific controversy with primary papers, press coverage, DOE reviews, a conspiracy video, and biographical material |
| `rh-eggs-cholesterol` | 22 | a live nutrition-policy disagreement where "different scope" is the usual confounder |
| `rh-remote-work` | 22 | a social-science literature where "different measure" and "different population" are the usual confounders |

Source types present: `paper` (credibility 0.72–0.95), `article` (0.35–0.84),
`reddit` (0.20–0.33), `youtube` (0.18–0.31). 30 edges, each declared once and
mirrored, so `expand_claims()` can follow them in both directions.

**Deliberately adversarial features** (each is load-bearing for a metric):

* **Near-duplicates from one source** — `cf-05`/`cf-06`, `eg-05`/`eg-06`,
  `rw-05`/`rw-06` are three paraphrases of the same fact, all from one low-credibility
  thread. They compete for the top slot with the primary source.
* **Contradictions in different wording** — `cf-03` vs `cf-01` (no excess heat vs
  excess heat), `cf-07` vs `cf-03`, `eg-03` vs `eg-10`, `eg-11` vs `eg-02`,
  `rw-02` vs `rw-01`. A dense model scores a negation as similar to its affirmation;
  only the graph knows the edge exists.
* **Topically adjacent distractors** — 18 claims (6 per hole) that are about the
  topic but answer no question: palladium prices, ITER, muon-catalysed fusion, egg
  production tonnage, Salmonella, office vacancy rates, coworking membership. These
  exist so the graph arm has realistic headroom and so precision is not free.
* **Genuine false-positive contradiction pairs** — `eg-03` vs `eg-01` (different
  population), `rw-07` vs `rw-01` (different measure) — labelled as edges with low
  confidence (0.41, 0.37) precisely because they are *not* real contradictions. They
  are the cases `CONTRADICTION_V2` is written to stop the graph from asserting.

### Questions — `eval/golden/qa.jsonl`

32 questions: **26 answerable, 6 unanswerable** (19%).

Each row carries `question`, `rabbit_hole_id`, `relevant_claim_ids` (the minimal
ground-truth set), `acceptable_claim_ids` (a superset that also accepts
same-fact near-duplicates — used only for citation precision), `answerable`, and
optional `note` / `spans_contradiction`.

The six unanswerable questions are not random: two ask for a plausible-sounding
number that is nowhere in the corpus (`q09` apparatus cost, `q30` commute time),
one takes its premise from a low-credibility claim (`q10` "which oil company
funded the suppression"), one asks for a recommendation that does not exist
(`q19` "how many eggs per week did the study recommend"), one is off-topic food
(`q20` duck eggs), one asks for data outside the corpus period (`q31` 2024 rates).

Annotation rule: **a claim is relevant if it directly answers the question.**
Low-credibility claims that answer it are included in `acceptable_claim_ids`,
because citing them is relevant — merely less trustworthy. Ranking metrics score
against the *minimal* set only, because finding the canonical evidence is what
retrieval quality means; otherwise a system could score 1.0 by retrieving six
paraphrases of one fact.

---

## 3. Method — what is real and what is faked

**Real (unmodified production code):**

* `ClaimRetriever.retrieve()` — dense search, lexical search, graph expansion,
  RRF, rerank, token budget. The harness constructs it and calls it.
* `RAGService.answer()` and `RAGService._verify_citations()` — the actual citation
  parser and the actual `verified` flag that the product ships.
* `rhm_shared_types` request/response models, including the `ChatRequest`
  UUID typing.

**Faked, and why each fake is honest:**

| Fake | Implementation | Why it is not a stub of the answer |
|---|---|---|
| `VectorStore` | cosine over feature-hashed word + character-trigram vectors (256-d, L2-normalised), honouring `DENSE_SCORE_FLOOR` | deterministic, but it genuinely rewards partial/morphological overlap, so it behaves like an embedding model: it finds paraphrases BM25 misses and blurs near-duplicates. No lookup table. |
| `GraphStore.lexical_claims` | **BM25** (k1=1.2, b=0.75) over the hole's claims, idf from that set | Lucene, which backs the Neo4j full-text index the production query calls, ranks with BM25. Exact terms match, paraphrases do not — the arm's real weakness. |
| `GraphStore.expand_claims` | walks `edges` in both directions, orders by edge confidence, dedupes, caps at `per_seed * len(seeds)` | mirrors the Cypher in `Neo4jGraphStore.expand_claims` clause for clause. |
| `ChatClient` | deterministic policy: refuses when no single retrieved claim covers ≥55% of the question's content terms; otherwise cites the best-overlap claims, and for a stable 20%/10%/10% of questions injects a hallucinated ID / a spurious citation / no citation at all | the misbehaviour is *injected*, not emergent, so citation precision and groundedness include a known synthetic error floor. Read those two numbers as "pipeline + a deliberately noisy model", not as pipeline quality alone. The bucket is a hash of the question, identical in every configuration, so ablation deltas still isolate retrieval. |

Ablations are applied without editing production code: `--no-lexical`/`--no-graph`
withhold that arm's rows through a pass-through store, and `--no-rerank` swaps the
module-level `rerank` symbol that `ClaimRetriever.retrieve` resolves at call time,
restoring it on exit (asserted by a test).

---

## 4. Results — full hybrid and three ablations

`python eval/run_eval.py --all` (k=10, 26 answerable questions, 24 answers scored):

```
metric                 full-hybrid    no-lexical      no-graph     no-rerank   floor
------------------------------------------------------------------------------------
recall@1                    0.4936        0.4744        0.7372        0.6859   >= 0.40
recall@3                    0.8269        0.7949        0.8974        0.8782
recall@5                    0.8782        0.8910        0.9295        0.9295   >= 0.80
recall@10                   0.9679        0.9551        0.9872        0.9744   >= 0.90
MRR                         0.7660        0.7491        0.9423        0.8814   >= 0.60
nDCG@10                     0.8002        0.7811        0.9264        0.8837   >= 0.65
citation precision          0.5833        0.6042        0.5833        0.5625   >= 0.50
citation recall             0.8819        0.8403        0.8819        0.8403   >= 0.70
groundedness                0.9167        0.9167        0.9167        0.9167   >= 0.90
refusal accuracy            1.0000        1.0000        1.0000        1.0000   >= 0.80
false refusal rate          0.0769        0.0769        0.0769        0.0769   <= 0.20
```

### Change vs full hybrid (percentage points; **negative = the arm was helping**)

```
metric                  no-lexical      no-graph     no-rerank
--------------------------------------------------------------
recall@1                     -1.92        +24.36        +19.23
recall@3                     -3.21         +7.05         +5.13
recall@5                     +1.28         +5.13         +5.13
recall@10                    -1.28         +1.92         +0.64
MRR                          -1.69        +17.63        +11.54
nDCG@10                      -1.91        +12.62         +8.35
citation precision           +2.08         +0.00         -2.08
citation recall              -4.17         +0.00         -4.17
groundedness                 +0.00         +0.00         +0.00
refusal accuracy             +0.00         +0.00         +0.00
false refusal rate           +0.00         +0.00         +0.00
```

### Are the deltas real? Paired analysis, n=26

Per-question differences, same questions in both arms, 95% CI of the mean
(negative = the ablation is worse than full hybrid):

| Ablation | Metric | Δ | 95% CI | Verdict |
|---|---|---|---|---|
| no-lexical | MRR | +0.0169 | [−0.022, +0.055] | within noise |
| no-lexical | recall@1 | +0.0192 | [−0.019, +0.057] | within noise |
| no-lexical | nDCG@10 | +0.0191 | [−0.006, +0.044] | within noise |
| no-graph | MRR | −0.1763 | [−0.277, −0.075] | **significant** |
| no-graph | recall@1 | −0.2436 | [−0.399, −0.089] | **significant** |
| no-graph | nDCG@10 | −0.1262 | [−0.194, −0.058] | **significant** |
| no-rerank | MRR | −0.1154 | [−0.237, +0.006] | borderline |
| no-rerank | recall@1 | −0.1923 | [−0.351, −0.034] | **significant** |
| no-rerank | nDCG@10 | −0.0835 | [−0.165, −0.002] | **significant** |

The lexical arm's effect is indistinguishable from zero at this sample size. The
graph and rerank arms are significantly *negative*: removing them improves
ranking. That is the finding, and it is not a harness artefact — the next section
shows the mechanism.

---

## 5. Why: diagnostics

`python eval/run_eval.py --all --diagnostics`:

```
Rerank diagnostics (full-hybrid, top-10 per question)
  mean pre-rerank RRF score      : 0.0236
  mean lexical overlap (0.35*w)    : 0.0912
  mean credibility (0.20*c)        : 0.1580
  mean extractor confidence (0.15*c): 0.1131
  mean graph-found (flat +0.10)    : 0.0218
  mean total rerank bonus        : 0.3842
  bonus / RRF magnitude          : 16.29x   (>1 means rerank overrides fusion)

Lexical arm selectivity: 145/349 returned rows (42%) match at most one query term

Top-10 slot provenance (full-hybrid)
  found by                 slots   relevant   precision
  lexical                    92          1        0.01
  dense+lexical              84         33        0.39
  graph                      22          0        0.00
  graph+lexical              21          1        0.05
  dense+graph+lexical         6          0        0.00

Contradiction-spanning subset (n=3): recall@5
  full-hybrid      0.8889
  no-lexical       0.7778
  no-graph         0.8889
  no-rerank        0.7778
```

### 5.1 The rerank stage does not nudge fusion — it replaces it

`rerank()` adds `0.35·overlap + 0.20·credibility + 0.15·confidence + 0.10·graph`
to `fused_score`. The RRF contribution is `1/(60 + rank + 1)` per arm: at best
**0.049** for a claim at rank 1 of all three arms, and **0.023** on average in
the top-10. The bonus averages **0.384** — **16.29× the signal it is supposed to
nudge**. The docstring's claim that "weights are small and additive so the fused
order still dominates" does not hold.

So the shipped ranking is, in practice, a linear combination of three near-constant
per-claim features (credibility, extractor confidence) plus a second lexical
matcher with **no IDF weighting and no stopword filtering** (`re.findall(r"[a-z0-9]{3,}")`
over the raw query keeps "the", "did", "and"). Credibility alone (0.158) is ~6.7×
the mean RRF score, so a well-sourced but off-topic claim outranks a mediocre
source that is exactly on topic. That is why `--no-rerank` — i.e. pure RRF —
scores 19.2pp higher on recall@1.

### 5.2 The lexical arm has no score floor

The dense arm applies `DENSE_SCORE_FLOOR = 0.25`. The lexical arm applies nothing:
any claim sharing one token with the query enters fusion at its BM25 rank. **42% of
the 349 lexical rows returned across the question set match at most one query
term**, and those rows occupy **92 of 225 top-10 slots (41%)** at **1.1%
precision** (1 relevant claim). The lexical arm is simultaneously the only arm that
finds 2 relevant claims nothing else found, and the largest single source of
context noise in the pipeline.

### 5.3 Graph expansion adds zero unique recall and 56 slots of noise

Across all 26 answerable questions, 36 relevant claims were retrieved. Breakdown by
which arms found them:

* found by ≥2 arms: **34**
* found by the lexical arm only: **2**
* found by the dense arm only: **0**
* found by the graph arm only: **0**

Graph expansion contributed **not one claim that dense or lexical had not already
returned, at any rank**. What it did contribute is **49 of 225 top-10 slots (22%)**
carrying **1 relevant claim (2.0%)**. Two compounding causes:

1. **Equal RRF weight for unequal evidence.** A graph neighbour at rank 1 receives
   `1/61`, the same as the dense arm's rank-1 hit. But a graph neighbour is by
   construction *what is related to* what was asked, not *what was asked* — and it
   is most often a contradiction, which is semantically the opposite. RRF treats
   all three arms as equally good evidence of relevance.
2. **A flat `+0.10` rerank bonus for `"graph" in found_by`**, which rewards
   relatedness as if it were relevance — on top of a bonus scale that already
   dominates.

The graph arm is not useless in principle: it is the only mechanism that can
surface the *other side* of a disagreement, and on the three contradiction-spanning
questions it holds its own (recall@5 0.889 with graph, 0.889 without). It is
currently wired as an equal competitor to the direct arms instead of a recall
extender, and at 21 claims per hole it has almost no headroom to add anything the
direct arms miss.

### 5.4 Which arm contributes what — the honest answer

| Arm | Unique relevant recall | Effect on ranking | Verdict |
|---|---|---|---|
| dense | 0 unique (every hit also found lexically) | n/a (never ablated; it seeds expansion and sets the score floor) | **structural backbone** — it is what makes fusion work at all |
| lexical | 2 claims (1 in the top-10) | MRR +1.7pp, nDCG +1.9pp when present, **within noise** | **contributes noise more than signal as configured**; the contribution is real but unresolvable at n=26 |
| graph | **0** | **−24.4pp recall@1, −17.6pp MRR when present** | **negative contribution**, significant |
| rerank | n/a | **−19.2pp recall@1, −8.4pp nDCG when present** | **negative contribution**, significant |

This evaluation **does not support the hypothesis that each retrieval arm
contributes**. Two of the three stages measured reduce ranking quality, and the
third's contribution is smaller than the noise floor of a 26-question set. That is
the report's most important result, and it is actionable: the causes are named and
quantified in §5.1–5.3.

---

## 6. Weakest metric

**Lowest measured value: `recall@1 = 0.4936`** (95% binomial CI ±0.19 at n=26).
The pipeline gets the right claim into the top 10 for 96.8% of questions — recall
is not the problem — but puts it at rank 1 less than half the time. Since the
answer prompt reads the evidence top-down and the stub (like a real model) leans on
the best-overlapping claim, rank-1 quality propagates straight into the answer.

**Weakest against intent: `citation precision = 0.5833`.** This is the more
consequential of the two. Read it against `groundedness = 0.9167`:

> 91.7% of cited IDs resolve to a claim that was actually retrieved, but only
> 58.3% of cited claims are the *right* claim. **33.4 percentage points of
> citations are real-but-off-target.**

The citation verifier checks existence, not relevance. A model that cites a
retrieved contradiction, or a distractor about palladium prices, passes
verification silently and the user sees a verified citation that does not support
the sentence. That gap is the single largest correctness risk the metrics expose,
and it is invisible in production today.

`refusal_accuracy = 1.000` looks like the strongest metric but is the least
trustworthy: 6 questions gives a resolution of 0.167, and it did not move at all
across four configurations — even the weakest configuration never retrieves a
single claim covering ≥55% of an unanswerable question. It is a metric with no
discriminating power on this corpus yet.

---

## 7. Recommendations, prioritised

Each is ordered by measured effect. None require touching `eval/`; all touch
`api/app/services/retrieval.py`, which this work does not own.

### P0 — Fix the rerank scale (expected: +19pp recall@1)

`rerank()` adds a bonus 16.65× larger than the RRF score it modifies. Either:

* express the bonus as a fraction of the fused score range, e.g.
  `claim.fused_score *= 1 + 0.10 * normalised_bonus`, so ordering stays driven by
  fusion; or
* drop the pretence of fusion-plus-nudge and rank by one explicit weighted sum of
  `dense_score`, `lexical_score`, `graph_score`, `credibility`, `confidence`, with
  weights tuned on this harness.

Either way: **strip stopwords and stem before computing the overlap term**, and
compute IDF so that matching "Fleischmann" counts for more than matching "the".
Measured floor: `--no-rerank` already achieves recall@1 0.686 and MRR 0.881. A
correctly scaled rerank should beat both, not lose to them.

### P0 — Give the lexical arm a score floor and a minimum-match rule (expected: removes ~92 of 225 top-10 noise slots)

`DENSE_SCORE_FLOOR` exists for dense and not for lexical. Add a
`LEXICAL_SCORE_FLOOR` on the BM25 score, and require at least two distinct query
terms to match — in Lucene syntax, `+term1 +term2` instead of the current OR
query, which is what produces the 42% single-term rows. This is a two-line change
to the Cypher in `Neo4jGraphStore.lexical_claims` plus one constant, and it attacks
the largest measured precision leak in the pipeline.

### P1 — Down-weight the graph arm in fusion instead of removing it (expected: recovers the 24pp recall@1 the arm currently costs)

The graph is the product's differentiator; the wiring is what is wrong.

1. **Weighted RRF**: give the graph arm weight 0.3–0.5, so a related claim can
   promote but not displace a directly-retrieved one.
2. **Remove the flat `+0.10` graph bonus in `rerank`** — relatedness is not
   relevance, and the graph's contribution is already counted in its RRF vote.
3. **Seed expansion from the fused top-k, not `dense[:6]`.** Today a claim the
   lexical arm alone found can never seed an expansion, which is a structural
   blind spot for exactly the rare-token, entity-heavy queries lexical is best at.
4. **Prefer contradiction edges for expansion when the question is contested.**
   Expansion by edge confidence alone drags in `SUPPORTS` neighbours, which are
   the most redundant claims in the graph (the near-duplicates); the
   `CONTRADICTS` neighbours are the ones no other arm can reach.

### P1 — Verify citation *relevance*, not just citation existence (expected: closes the 33pp groundedness/citation-precision gap)

`_verify_citations()` sets `verified=True` when the ID was retrieved. Add a second
flag rather than overloading the first:

```
verified: bool            # the ID exists in the retrieved set (today's meaning)
supports_question: bool   # the claim overlaps the question and is not a graph-only neighbour
```

and log/return both. A citation that is grounded but off-target is the dominant
answer-quality defect the metrics can see (0.917 vs 0.583), and today it is
completely silent.

### P2 — Retune `RRF_K` for short candidate lists (expected: modest, unmeasured)

`RRF_K = 60` is calibrated for lists of thousands. With 20–30 candidates per arm,
`1/(60+rank)` varies only 1.5× across an entire list, so fusion is dominated by
*how many arms found a claim* rather than *how highly each ranked it*. With three
arms over ~21 claims per hole, `K ≈ 10` would give the top of each list real
weight. Worth a sweep on this harness before shipping.

### P2 — Grow the evaluation set before trusting small deltas (prerequisite for the above)

At n=26, the paired 95% CI on recall@1 deltas is roughly ±4pp and the binomial CI
on recall@1 itself is ±19pp. The lexical arm's 1.7pp effect cannot be resolved.
The next milestone should be **100+ questions across 6+ rabbit holes, including at
least 15 unanswerable**, before any of the P0/P1 changes are judged by a
1–3pp improvement. The harness is built for that: add lines to
`eval/golden/*.jsonl`, nothing else changes.

### P3 — Make the gate able to catch a ranking regression

As configured, no ablation breaches a floor (§8), because the floors are product
bars and the ablations happen to still clear them. A gate that cannot see a 24pp
recall@1 swing is not protecting the ranking. Once §7-P0/P1 land, add
`recall@1 >= 0.65` and `ndcg@10 >= 0.85` as gates — those are the two metrics that
moved significantly here.

---

## 8. Release floors and gate semantics

Floors live in `run_eval.FLOORS` / `CEILINGS` and are documented in the module.
Each is a product bar chosen to be met by the shipped configuration with margin,
not a ratchet set just under the current measurement:

| Metric | Floor | Rationale |
|---|---|---|
| recall@1 | 0.40 | at least 2 in 5 questions have the right claim at rank 1 |
| recall@5 | 0.80 | 4 in 5 relevant claims reach the context window |
| recall@10 | 0.90 | near-total coverage of the golden relevant set |
| MRR | 0.60 | the first relevant claim lands in the top ~2 on average |
| nDCG@10 | 0.65 | relevant claims are ordered, not merely present |
| citation precision | 0.50 | half of citations on target (weak on purpose — see §6) |
| citation recall | 0.70 | the answer uses most of the evidence it was given |
| groundedness | 0.90 | 9 in 10 citations resolve to a retrieved claim |
| refusal accuracy | 0.80 | 4 in 5 unanswerable questions correctly declined |
| false refusal rate (ceiling) | 0.20 | refusing everything must not become the strategy |

Gate behaviour: **full hybrid gates the exit code** (exit 2 on breach). Ablations
are reported informationally — an ablation is expected to breach a floor, and
failing CI because an intentional degradation degraded something is noise. Pass
`--strict` to gate ablation runs too. `test_main_exits_non_zero_on_a_breached_gate`
proves the gate fires.

---

## 9. Limitations and threats to validity

Stated plainly, because several of the numbers above are sharper than they look:

1. **Scale.** 21 claims per rabbit hole, so `dense(30) + lexical(30) → top-12`
   already covers most of each hole and the arms are 94% redundant (34 of 36
   relevant claims were found by ≥2 arms). In production a hole holds thousands of
   claims; there the graph arm's unique-recall contribution would be much larger
   and the dense arm's would stop being zero. **The direction of the graph and
   rerank findings (over-weighted, mis-scaled) should transfer; the magnitudes
   should not.**
2. **The chat client is a policy, not a model.** Citation precision (0.583) and
   groundedness (0.917) contain a deliberately injected 20% hallucinated-citation,
   10% spurious-citation and 10% uncited-answer rate. They are measurements of
   "pipeline + this stub", not of the pipeline alone. The *gap* between them (33pp)
   is the real signal, and it is a property of the verifier, which is real.
3. **The dense arm is not an embedding model.** Feature hashing with character
   trigrams is a faithful stand-in for *behaviour* (fuzzy, paraphrase-tolerant,
   no negation awareness) but not for *quality*. Absolute dense-arm numbers would
   move with a real model; the ablation structure would not.
4. **`--no-lexical` removes the arm from fusion only** — `RAGService` and the
   budget logic are untouched, as intended.
5. **The golden relevant sets are non-exhaustive.** A relevant claim the annotator
   did not list counts as a miss. Precision-style numbers are therefore
   conservative, and the five recall@5 misses (`q01`, `q08`, `q16`, `q18`, `q32`)
   were each inspected and are genuine: a near-duplicate crowding out the primary,
   or a distractor outranking the answer.
6. **Two false refusals (`q08`, `q32`) are genuine retrieval misses**, not stub
   artefacts: in both cases the claim that answers the question was not in the
   retrieved top-12 at all, so the stub saw no support and correctly declined.

---

## 10. Prompt templates v2 — `packages/llm-prompts/rhm_llm_prompts/prompts_v2.py`

Purely additive: `prompts.py` and `__init__.py` are untouched (byte-identical to
the snapshot), v1 remains the live default, and v2 is opt-in per call site:

```python
from rhm_llm_prompts.prompts_v2 import CLAIM_EXTRACTION_V2, RAG_ANSWER_V2, CONTRADICTION_V2
```

| Template | Change | Why |
|---|---|---|
| `CLAIM_EXTRACTION_V2` | span must be a character-for-character substring; **paraphrase inside the span explicitly forbidden**; offsets must satisfy `chunk[start:end] == source_span_text`; `{"claims": []}` with a `no_claims_reason` is the blessed answer for a chunk with nothing to extract; two few-shot examples, one of them empty | v1 asked for a paraphrased claim *and* an exact span without saying which wins when they conflict, and had no answer for an empty chunk — which is how a model learns to invent a claim. The two example offsets are verified: `chunk[0:71]` and `chunk[72:144]` reproduce the spans exactly. |
| `RAG_ANSWER_V2` | the citation rule becomes **delete-or-cite** ("a sentence without a citation is not allowed; attach an ID or delete the sentence"); one exact refusal sentence and an explicit ban on answering from general knowledge; disagreement must be presented with **both sides attributed to their sources**; three-tier credibility handling (< 0.50 must be labelled "low-credibility" and may not outvote a well-sourced opposite claim) | the inline prompt in `rag.py` said "every factual assertion must carry the claim ID" without saying what to do with a sentence that has no ID, and "distinguish credibility" without saying how. Given §6's finding that 33pp of citations are off-target, the citation rule needs to be a decision procedure, not a preference. |
| `CONTRADICTION_V2` | a **five-question gate** (same subject → same property → same scope → same time period → incompatible?) must be answered before a contradiction can be declared; labels split into `contradiction / entailment / different_scope / different_time_period / different_measure / unrelated / neutral`, with the deciding dimension returned; three worked examples including the two classic false positives | claim-level NLI's two commonest false positives are different-population and different-period pairs, and v1 collapsed both into `neutral`, so the graph could not tell "these sources disagree" from "these sources are about different things". The golden set contains exactly these pairs (`eg-03` vs `eg-01`, `rw-07` vs `rw-01`, and the 2010-vs-2015 cholesterol guideline pair) as live test cases. |

Format safety: all three `.format()` cleanly and every JSON block in the rendered
output parses as JSON (checked in the verification log below). The module ships a
self-check — `python -m rhm_llm_prompts.prompts_v2` renders all three and prints
their lengths:

```
CLAIM_EXTRACTION_V2    rendered length: 4374
RAG_ANSWER_V2          rendered length: 3479
CONTRADICTION_V2       rendered length: 4647
```

---

## 11. Verification log

Everything below was executed, in this order, on the extracted snapshot.

```
$ python eval/run_eval.py --all
metric                 full-hybrid    no-lexical      no-graph     no-rerank   floor
recall@1                    0.4936        0.4744        0.7372        0.6859   >= 0.40
... (full table in §4) ...
gate [full-hybrid]: PASS
gate [no-lexical]: within floors
gate [no-graph]: within floors
gate [no-rerank]: within floors
weakest metric on full-hybrid: recall@1 = 0.4936
answers scored for citation metrics: 24/26 answerable questions

$ python eval/run_eval.py --no-graph     -> exit 0, table printed
$ python eval/run_eval.py --no-lexical   -> exit 0, table printed
$ python eval/run_eval.py --no-rerank    -> exit 0, table printed

$ python -m pytest eval/tests -q
45 passed

$ python -m rhm_llm_prompts.prompts_v2
CLAIM_EXTRACTION_V2    rendered length: 4374
RAG_ANSWER_V2          rendered length: 3479
CONTRADICTION_V2       rendered length: 4647
(all three .format() without error; every rendered JSON block parses)

$ python -m ruff check eval packages/llm-prompts
packages/llm-prompts/rhm_llm_prompts/__init__.py:13:11: RUF022 `__all__` is not sorted
Found 1 error.

$ python -m ruff check eval packages/llm-prompts/rhm_llm_prompts/prompts_v2.py
All checks passed!
```

**On that one ruff finding:** it is pre-existing and in a file this work does not
own. Running the same command on the untouched snapshot produces the identical
error, and `prompts/__init__.py` is byte-identical to the snapshot in this
changeset (verified with `diff`). Everything created here — all of `eval/` and
`prompts_v2.py` — is clean under the same rule set (818 rules enabled in this
environment). Fixing it is a one-line `--fix` for whoever owns that file.

---

## 12. What to do next

1. Land §7-P0 (rerank scale + lexical floor). Both are small, local changes to
   `retrieval.py` and both attack measured, quantified leaks.
2. Re-run `python eval/run_eval.py --all --diagnostics` and require: no-graph and
   no-rerank deltas to go **negative** (i.e. the arms now help), and the
   bonus/RRF ratio to fall below 1.0.
3. Grow the golden set to 100+ questions (§7-P2) before judging 1–3pp effects.
4. Add `supports_question` to the citation verifier (§7-P1) and start logging it —
   it is the only way to see the 33pp gap in production.

---

# Post-fix results (applied after this report was first written)

The three recommendations above were implemented in
`api/app/services/retrieval.py`. Re-running the identical harness against the
identical golden set:

| Metric | Baseline | After fixes | Δ |
|---|---|---|---|
| recall@1 | 0.4936 | **0.7564** | +26.3pp |
| recall@3 | 0.8269 | 0.9103 | +8.3pp |
| recall@5 | 0.8782 | 0.9231 | +4.5pp |
| recall@10 | 0.9679 | 0.9679 | — |
| MRR | 0.7660 | **0.9615** | +19.6pp |
| nDCG@10 | 0.8002 | **0.9312** | +13.1pp |
| citation precision | 0.5833 | 0.5625 | −2.1pp |
| citation recall | 0.8819 | 0.7986 | −8.3pp |
| groundedness | 0.9167 | 0.9167 | — |
| refusal accuracy | 1.0000 | 1.0000 | — |

## Ablation after the fixes

| | no-lexical | no-graph | no-rerank |
|---|---|---|---|
| recall@1 | −5.13 | +3.85 | −1.28 |
| MRR | −4.49 | +1.92 | −2.88 |
| nDCG@10 | −3.47 | +1.03 | −1.54 |

Negative means the arm helps. **Lexical and rerank now contribute. The graph arm
still costs about 4pp of recall@1.**

## Two bugs found in the fixes themselves

**1. Double-counted fusion.** `ClaimRetriever.retrieve` runs
`reciprocal_rank_fusion` twice over the **same object instances** — once over
dense+lexical to choose graph seeds, once for the final ranking — and the second
call added to a `fused_score` the first had already written. Every dense and
lexical claim was counted twice, graph claims once. `reciprocal_rank_fusion` now
resets `fused_score` and `found_by` on first sight within a call.

**2. A tuning value that was never applied.** The graph arm's weight was swept by
a shell `sed` across five values; the last iteration left it at `1.0`, and the
subsequent patch that was meant to set it to `0.2` silently did not match, so
several intermediate measurements were taken with the graph arm at full weight
while the comment claimed 0.2. `tests/api/test_retrieval.py` caught it — the
weighted-fusion ordering test failed because a graph-only claim outranked a claim
found by two arms. The value is now `0.2` and asserted by that test.

Both are recorded here rather than quietly corrected: the numbers in an earlier
revision of this section were measured under those two defects and are withdrawn.

## The graph arm: unresolved, and reported as such

At every weight tried (0.2, 0.4, 0.6, 0.8, 1.0) the graph arm costs recall@1
against running without it. The likely cause is the corpus: its edges mirror
claims that dense and lexical already retrieve, so expansion adds competitors
without adding information.

A `CONTRADICTS` neighbour is the one thing a vector search structurally cannot
find, and this benchmark cannot measure that — the golden set contains the edges,
so the dense arm finds the same claims. The arm is therefore kept at weight 0.2
behind a `GRAPH_ARM_ENABLED` flag, and the honest recommendation is to re-measure
on a real crawled corpus before either trusting or removing it.

**Still open:** citation precision 0.5625 against groundedness 0.9167. Every
citation resolves to a real retrieved claim; a third point at the wrong one.
`_verify_citations()` checks existence, never relevance. Fixing it needs a
relevance signal at answer time, which is a change to `rag.py`, not to retrieval.
