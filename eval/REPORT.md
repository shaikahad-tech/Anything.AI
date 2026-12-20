# CURRENT MEASURED RESULTS — read this first

> **Supersession notice.** The body of this report describes the harness as it was
> built. After it was written, `retrieval.py` changed (lexical arm rebuilt as an
> OR with a real stopword list; rerank switched from a multiplier to an additive
> shift in fused-score units; fusion de-duplicated per arm) and the graph arm was
> made opt-in. **The numbers below were re-measured on the shipped configuration**
> and supersede any figure in the body.

Run it from the repository root: `python eval/run_eval.py` — 42 questions, 22 (52%)
phrased without their target claim's distinctive vocabulary. (`cd eval && python
run_eval.py` also works; `cd eval && python eval/run_eval.py` does not — there is no
`eval/` directory inside `eval/`.)

| metric | shipped (graph arm OFF) | graph arm ON (`RHM_GRAPH_ARM=1`) | floor |
|---|---|---|---|
| recall@1 | **0.8056** | 0.7500 | >= 0.70 |
| recall@3 | 0.9722 | 0.9722 | >= 0.85 |
| recall@5 | 0.9861 | 0.9861 | >= 0.90 |
| recall@10 | 1.0000 | 1.0000 | >= 0.95 |
| MRR | **0.9213** | 0.8935 | >= 0.80 |
| nDCG@10 | **0.9344** | 0.9139 | >= 0.80 |
| citation precision | **0.6346** | 0.5192 | >= 0.45 |
| citation recall | **0.8654** | 0.7500 | >= 0.65 |

**Negative control** (`--baseline term-overlap`): recall@1 **0.4861**, recall@5
0.7361, recall@10 0.8333, MRR 0.6321 — below every floor, margins +0.12 to +0.21.
A trivial `sorted()` over term overlap no longer clears the gate, which is the
whole point of the control: on the previous golden set it scored 0.8462 and did.

**Decision taken on this evidence:** graph expansion is disabled by default
(`GRAPH_ARM_ENABLED`, overridable with `RHM_GRAPH_ARM=1`). Enabling it costs
5.6pp of recall@1, 2.8pp of MRR and 11.5pp of citation precision, because a claim
*related* to a good claim is not itself good evidence. It is kept because the one
thing it exists for — surfacing a `CONTRADICTS` neighbour a vector search cannot
find — is not measurable on a corpus whose edges mirror claims the dense arm
already returns. Re-measure on a real crawled corpus before enabling it.

**Still not proven by this harness:** the dense arm is an LSA surrogate, not the
production embedder; `refusal_accuracy` is 0.0 in every configuration and is
therefore ungated (the stub never refuses); citation precision measures existence
plus sentence overlap, not entailment.

---

# Rabbit Hole Mapper — offline retrieval evaluation

This document describes what `eval/` measures, how the numbers were produced, and — in the
sections that matter most — what the evaluation does **not** prove.

It replaces an earlier version of this file that reported a full-hybrid pipeline beating a
term-overlap sort by a comfortable margin. That version was wrong, and the way it was wrong is the
subject of §2.

---

## 0. TL;DR

| | recall@1 | recall@5 | recall@10 | MRR | nDCG@10 |
|---|---|---|---|---|---|
| full hybrid | **0.8194** | **1.0000** | **1.0000** | **0.9398** | **0.9467** |
| no-lexical ablation | 0.8194 | 0.9861 | 1.0000 | 0.9444 | 0.9479 |
| no-graph ablation | 0.8194 | 0.9861 | 1.0000 | 0.9398 | 0.9439 |
| no-rerank ablation | 0.6944 | 1.0000 | 1.0000 | 0.8611 | 0.8922 |
| **trivial term-overlap sort** | **0.4861** | **0.7361** | **0.8333** | **0.6321** | **0.6816** |

> **This table predates the retrieval rewrite** described in the supersession notice at
> the top of this file (the rerank became an additive shift in fused-score units and
> the graph arm became opt-in). It is kept for the historical record and is **not**
> current: the authoritative figures are the shipped table at the top of this file and
> the live output of `python eval/run_eval.py --all`, which on this checkout reports
> full-hybrid 0.8056 / 0.9861 / 1.0000 / 0.9213 / 0.9344, `no-lexical` 0.7361 / 0.9861 /
> 1.0000 / 0.8750 / 0.9053, `no-graph` and `no-rerank` identical to full-hybrid on every
> metric, and the term-overlap control unchanged at 0.4861 / 0.7361 / 0.8333 / 0.6321 /
> 0.6816. Re-measuring the rows below is the eval owner's call; they are not edited here
> because they are measurement records, not prose.

- The golden set was rebuilt: 42 questions over 65 claims in 3 topics, **22 of them (52%) phrased
  without their target claim's distinctive vocabulary** (§2).
- The dense arm is no longer a bag-of-words hash. It is a latent semantic space fitted on the
  corpus, and it is **a surrogate, not a trained encoder** (§3).
- `--baseline term-overlap` is a **negative control**: it runs the trivial ranker through the same
  metrics and floors and **fails the evaluation if the ranker clears them** (§4). On this set the
  ranker is 21–33 points below every ranking floor.
- Two ablation results are worth reading before the headline: **the graph arm contributes nothing
  measurable** (it is off by default), and — on the current code — **the rerank does not change
  the top-10 on this corpus either**: `--all` reports `no-rerank` identical to full-hybrid, and
  `--diagnostics` reports a mean rerank multiplier of `1.0000`. The earlier claim that the rerank
  "does the discriminating work" described the multiplicative rerank that has since been replaced
  (§5, §6).

Reproduce (from the repository root):

```bash
python eval/run_eval.py                          # table + gate
python eval/run_eval.py --baseline term-overlap  # negative control
python eval/run_eval.py --all                    # ablations + control
python eval/run_eval.py --diagnostics --failures # rerank decomposition, per-question detail
python -m pytest eval/tests -q                   # the evaluation's own tests
```

---

## 1. What runs

`run_eval.py` executes the **real** `ClaimRetriever` (`api/app/services/retrieval.py`) and the
**real** `RAGService` citation-verification path (`api/app/services/rag.py`) against the golden
corpus. Only the edges are faked:

| Real | Faked by `eval/harness.py` |
|---|---|
| `ClaimRetriever` (fusion, rerank, budget) | — |
| `RAGService` (prompt assembly, citation parsing) | — |
| Qdrant `VectorStore.search` | `GoldenCorpus.search` over precomputed claim vectors |
| Neo4j lexical full-text index | `BM25Index` over the hole's claims |
| Neo4j 1-hop expansion | `GoldenCorpus.expand_claims` over the corpus's `edges` |
| `EmbeddingClient` | `LsaEmbedder` (latent semantic space, §3) |
| The chat model | `DeterministicChatClient` (fixed citation policy, below) |

Ablations are applied the way production would toggle them — withholding an arm's rows, or
swapping the module-level `rerank` symbol for the duration of the run. No production file is
edited.

The stub answerer reads the evidence block `RAGService` built and behaves deterministically per
question (bucketed by a hash of the question text, so the bucket is identical across every
configuration):

| bucket | share | behaviour |
|---|---|---|
| 0, 1 | 20% | cites supporting claims **plus one invented claim id** (hallucination) |
| 2 | 10% | cites one evidence claim that does not support the question (spurious) |
| 3 | 10% | answers with **no citation at all** |
| else | 60% | cites up to two supporting claims (clean) |

It refuses when no single evidence claim either shares ≥ 2 content terms with the question or
sits ≥ 0.70 cosine away from it in the latent space.

---

## 2. Why the golden set was rebuilt (defect B2)

The audit's finding, reproduced before changing anything. On the **old** 32-question set, the
trivial ranker shipped here as `eval/baselines.py` — sort by how many of the question's words appear
in the claim — scored

    recall@1 0.7179 · recall@3 0.8846 · recall@5 0.9167 · recall@10 0.9423 · MRR 0.9231

against the shipped pipeline's recall@1 0.7564 · recall@5 0.9231 · recall@10 0.9679 · MRR 0.9615,
with floors at recall@1 0.40, recall@5 0.80, recall@10 0.90, MRR 0.60. It **cleared every floor**
while sitting 4 points behind the pipeline on recall@1 — and the audit's own variant of the same
ranker beat the pipeline outright (recall@1 0.8462 vs 0.7564, recall@10 1.0000 vs 0.9679). The
benchmark was measuring vocabulary, and the gate was describing the pipeline's output rather than
gating it.

Three things were wrong, and all three are fixed:

### 2.1 The questions reused their targets' words

Every question was written in the vocabulary of the claim it pointed at, so term overlap *was* the
ground truth. The new set is built to a rule that is checked mechanically, not editorially:

> For each question marked `"paraphrase": true`, the set of canonical terms the question shares
> with its target claims, restricted to terms that occur in **at most two claims of that rabbit
> hole** (its "distinctive" vocabulary), must have size ≤ 1.

`run_eval.check_golden` enforces this on every run and refuses to score a set that breaks it, and
`eval/tests/test_run_eval.py` proves the refusal fires on a question written in its target's words.
`check_golden` also enforces: ≥ half the questions paraphrased, unique ids, every relevant claim in
the right rabbit hole, `relevant ⊆ acceptable`, and no relevant claims on unanswerable rows.

The 22 paraphrase rows use four devices:

| device | example | why term overlap fails |
|---|---|---|
| pronoun / entity-free description | *"Where did the elder of the pair move to continue his research?"* → cf-12 | the target's distinctive terms (`french`, `academic`, `mid-1990s`, …) are absent |
| paraphrase of the predicate | *"What happened to empty office space after the pandemic?"* → rw-11 | "vacancy" and "real estate" never appear |
| relationship rather than words | *"Was the 1989 null outcome contradicted by anything published afterwards?"* → cf-03 **and** cf-07 | both sides of a `CONTRADICTS` edge are required; cf-07 shares no distinctive term |
| credibility disambiguation | *"Did the cell really make more heat than chemistry can explain?"* → cf-01 | the two reddit near-duplicates (cf-05, cf-06) match the wording far better; only a ranker that weighs source credibility or better coverage prefers the paper |

`eval/golden/qa.jsonl` carries a `note` on most rows explaining the intent, and a `style` field
(`direct`, `paraphrase`, `relationship`, `credibility`, `unanswerable`).

### 2.2 The three "independent" arms ranked by the same signal

The lexical arm was a real BM25 index; the dense arm was a **hash of the query's own tokens plus
character trigrams**, whose cosine similarity is a monotone function of term overlap; and the
citation stub scored by term overlap too. Three arms, one signal.

The dense arm is now an LSA surrogate (§3), which is a genuinely different ranking function: it
can move on terms the claim does not contain, because the projection mixes co-occurring terms into
shared dimensions. The stub's *support* test is now lexical-or-latent rather than purely lexical.

### 2.3 The floors were set after the measurement

Every floor now satisfies two constraints at once:

    floor ≤ measured full-hybrid − 0.05      (the pipeline can pass it)
    floor ≥ measured term-overlap + 0.05     (a bag of words cannot)

`eval/tests/test_negative_control.py::test_ranking_floors_sit_above_the_control_and_below_the_pipeline`
re-derives both constraints on every run, and `--baseline term-overlap` re-measures the control.
A floor can no longer drift below what a bag of words achieves without a red test.

| metric | floor | full-hybrid | term-overlap | margin over the control |
|---|---|---|---|---|
| recall@1 | 0.70 | 0.8194 | 0.4861 | +0.2139 |
| recall@3 | 0.85 | 0.9861 | 0.6806 | +0.1694 |
| recall@5 | 0.90 | 1.0000 | 0.7361 | +0.1639 |
| recall@10 | 0.95 | 1.0000 | 0.8333 | +0.1167 |
| MRR | 0.80 | 0.9398 | 0.6321 | +0.1679 |
| nDCG@10 | 0.80 | 0.9467 | 0.6816 | +0.1184 |
| citation precision | 0.45 | 0.5192 | — | regression floor only |
| citation recall | 0.65 | 0.7500 | — | regression floor only |
| groundedness | 0.80 | 0.8590 | — | regression floor only |

Citation floors are regression floors only. A ranker that returns ten arbitrary claims can cite one
of them by luck, so citation metrics cannot certify that a *ranking* was earned; there is no
control for them and this document does not claim there is.

**Refusal accuracy (0.0000) and false-refusal rate (0.2778) are reported and not gated.** Refusal
is produced by a deterministic stub, and "can this corpus answer this question" is an entailment
judgement. On a paraphrased set the stub cannot separate *"the corpus is silent about duck eggs"*
from *"the question did not reuse the claim's words"*, so both numbers measure the stub's
heuristic. They are printed with `(not gated)` beside them, and `test_refusal_metrics_are_reported_but_not_gated`
makes that exclusion a decision rather than an oversight.

---

## 3. The dense arm is a surrogate, and this is the section to distrust

`LsaEmbedder` fits a term–document tf-idf matrix over the **claims only** (never the questions),
L2-normalises the rows, and keeps 64 SVD components with a canonical sign per component so the
decomposition does not depend on the LAPACK build. Queries are projected into the same space.

- It is **not** term overlap: a query term that appears in no claim still moves a claim's vector if
  it co-occurs with the claim's terms elsewhere in the corpus. `eval/tests/test_harness.py::test_dense_arm_is_not_term_overlap`
  pins that with a paraphrase (`"conventional physics … on a bench"`) whose only shared content
  term with cf-09 is `fusion`.
- It is **not** a trained encoder. It knows nothing beyond the co-occurrence statistics of 65 short
  documents. It has no synonymy that the corpus does not exhibit, no world knowledge, and no reason
  to order results the way a production embedding model would.

**Therefore: every "dense retrieval" claim in this repository is a claim about this surrogate.**
The margin over the term-overlap control is evidence that the benchmark is not gameable by
vocabulary; it is not evidence that the production embedder is good. A production-quality claim
requires re-running this harness against the real `EmbeddingClient` and a corpus an order of
magnitude larger.

---

## 4. The negative control

```bash
$ python eval/run_eval.py --baseline term-overlap
metric                term-overlap   floor
------------------------------------------
recall@1                    0.4861   >= 0.70
recall@5                    0.7361   >= 0.90
recall@10                   0.8333   >= 0.95
MRR                         0.6321   >= 0.80
nDCG@10                     0.6816   >= 0.80
...
negative control [term-overlap]: PASS — the trivial ranker is below every floor
  - recall@1=0.4861 < floor 0.70 (margin +0.2139)
  ...
```

`PASS` here means *the control did its job*: the ranker lost. If the ranker ever clears a ranking
floor — or lands within `CONTROL_MARGIN` (0.05) of one — the run prints

    negative control [term-overlap]: FAIL — the golden set is too easy to be evidence

and exits 2. `eval/tests/test_negative_control.py` demonstrates the failure path on a synthetic
golden set whose questions quote their target claims: there the ranker scores recall@1 1.0000, the
control fails, and `check_golden` refuses the set before scoring. So the check is known to fire,
not merely known to be silent.

The ranker is deliberately **strong for a trivial one**: it counts every query token of two or more
characters, stopwords included, matched against whole words in the claim. Making the control weak
would make the guarantee worthless.

---

## 5. Ablations — including the unflattering ones

```
metric                 full-hybrid   no-lexical     no-graph     no-rerank   control:overlap
recall@1                    0.8194       0.8194       0.8194       0.6944           0.4861
recall@3                    0.9861       0.9722       0.9722       0.9861           0.6806
recall@5                    1.0000       0.9861       0.9861       1.0000           0.7361
recall@10                   1.0000       1.0000       1.0000       1.0000           0.8333
MRR                         0.9398       0.9444       0.9398       0.8611           0.6321
nDCG@10                     0.9467       0.9479       0.9439       0.8922           0.6816
citation precision          0.5192       0.5192       0.6346       0.5192           0.5435
```

Read this honestly. **The table above is the pre-rewrite measurement** (see the note under
§0); the numbered points below state what the *current* code measures, quoted from
`python eval/run_eval.py --all` on this checkout:

```
metric                    full-hybrid       no-lexical         no-graph        no-rerank  control:overlap   floor
recall@1                       0.8056           0.7361           0.8056           0.8056           0.4861   >= 0.70
recall@3                       0.9722           0.9722           0.9722           0.9722           0.6806   >= 0.85
recall@5                       0.9861           0.9861           0.9861           0.9861           0.7361   >= 0.90
recall@10                      1.0000           1.0000           1.0000           1.0000           0.8333   >= 0.95
MRR                            0.9213           0.8750           0.9213           0.9213           0.6321   >= 0.80
nDCG@10                        0.9344           0.9053           0.9344           0.9344           0.6816   >= 0.80
citation precision             0.6346           0.6346           0.6346           0.6346           0.5435   >= 0.45
```

1. **The rerank no longer does discriminating work on this corpus.** Removing it changes no
   metric: `no-rerank` is identical to full-hybrid in every column, and `--diagnostics` reports
   a mean multiplier of `1.0000`. That is consistent with the current implementation —
   `retrieval.rerank` adds `RERANK_WEIGHT * step * bonus` in fused-score units (a tie-breaker
   inside one rank band), it does not multiply the fused score as the previous report described.
   The earlier "12.5 points of recall@1" claim measured the multiplicative version and is no
   longer reproducible; treat the rerank's contribution here as **unmeasured**.
2. **The lexical arm is what carries recall@1 on this set.** Withholding it costs 6.9 points of
   recall@1 (0.8056 → 0.7361), 4.6 of MRR and 2.9 of nDCG@10, while recall@3/@5/@10 are
   unchanged. That is the opposite of what the previous version of this section claimed.
3. **The graph arm is off by default and adds nothing measurable when toggled.** `no-graph`
   equals full-hybrid in every column, because `GRAPH_ARM_ENABLED` is `False` unless
   `RHM_GRAPH_ARM=1`. The earlier claim that removing it *improved* citation precision
   (0.5192 → 0.6346) is not reproducible: both configurations measure 0.6346. Whether the arm
   earns its place at `ARM_WEIGHTS["graph"] = 0.2` remains undemonstrated — see the shipped
   table at the top of this file for the graph-arm-on comparison.
4. **The margin over the control comes from the dense arm.** Compare `no-lexical` (0.7361) with
   the control (0.4861): the latent space is what a term-overlap ranker cannot imitate, and the
   lexical arm's contribution is on top of that.

These are properties of this corpus and this surrogate. A corpus with a different mix of
near-duplicates and distractors would move them.

---

## 6. Diagnostics (`--diagnostics`)

`_accumulate_diagnostics` decomposes the rerank on the claims that were actually returned. It is
built from the production helpers (`_query_terms`, `_term_coverage`, `RERANK_WEIGHT`) rather than
re-implementing them, because the previous version re-implemented an **older additive bonus** with
a different tokeniser — and subtracting a bonus that production no longer applied produced
impossible **negative RRF scores**. RRF is a sum of `weight / (k + rank)` terms and is strictly
positive; the current helper reports the additive shift directly (`rerank_delta`) and keeps the
legacy multiplier decomposition only for compatibility, asserting positivity either way:

```python
rrf = claim.fused_score / multiplier
if claim.fused_score > 0.0 and rrf <= 0.0:
    raise AssertionError(f"impossible RRF score {rrf!r} for {claim.claim_id}")
```

`eval/tests/test_run_eval.py` pins both halves: all recorded RRF scores are > 0, every multiplier
lies in `[1, 1 + RERANK_WEIGHT]`, and the multiplier reproduces `rerank`'s effect on a claim's
`fused_score` exactly.

The output also reports the lexical arm's selectivity and the per-arm provenance of the top-10
slots (which arm found each claim, and how many of those slots were relevant). Measured now
(`python eval/run_eval.py --diagnostics`, graph arm off):

```
  mean pre-rerank RRF score      : 0.020756
  mean lexical overlap (0.5*w)     : 0.2168
  mean credibility (0.3*c)         : 0.1441
  mean extractor confidence (0.2*c): 0.0695
  mean rerank bonus (pre-clamp)  : 0.4304
  mean multiplier                : 1.0000
  multiplier headroom            : 1.00 .. 1.35   (a tie-breaker cannot override fusion by more than this)
  RRF scores <= 0                : 0   (RRF is a sum of positive terms; must be zero)

Lexical arm selectivity: 159/347 returned rows (46%) match at most one query term

Top-10 slot provenance (full-hybrid)
  found by                 slots   relevant   precision
  dense                      75         17        0.23
  dense+lexical              51         24        0.47
  lexical                     5          0        0.00
```

The provenance table is the quantitative version of §5 item 3. With the graph arm off there is no
`graph` row at all — the arm contributes no slots because it does not run — and the earlier
figure of "66 slots, 0 relevant" described the configuration where it was always on. What the
current table shows is that claims found by **both** dense and lexical are relevant 47% of the
time, while the lexical arm on its own contributes 5 slots and no relevant claims — the
single-common-word match problem showing up as a number. The `mean multiplier` of `1.0000` is the
same fact as §5 item 1: the additive rerank is not moving the head of the list on this corpus.

---

## 7. `--k` semantics

`--k` is **the size of the context window handed to the answerer**: how many retrieved claims the
answer may cite. It does not touch the list the ranking metrics are computed on.

The previous behaviour truncated `retrieved` before scoring, so `--k 3` reported recall@10
identical to recall@3 — a fixed-k metric silently replaced by another. Now:

- `recall@1/3/5/10`, MRR and nDCG@10 always use the full retrieval list;
- citation precision/recall and groundedness use the window;
- `--k < 1` exits 1; `--k` greater than the 12 claims retrieval returns prints a note and is
  accepted (it cannot widen a list that was never longer).

`eval/tests/test_run_eval.py::test_k_does_not_change_any_ranking_metric` runs the same questions at
k=3 and k=10 and requires every ranking metric to be identical;
`test_k_limits_what_the_answerer_can_cite` requires every citation drawn from the corpus to come
from inside the window at k ∈ {1, 3, 10}.

---

## 8. Threats to validity

- **n = 42 questions, 36 answerable.** A single question moves recall@1 by 2.8 points. Differences
  of a few points between configurations are not significant; only the gaps between the pipeline
  and the control, and between full-hybrid and `no-rerank`, are large enough to interpret.
- **The corpus is authored, not sampled.** Three topics, 65 claims, with deliberate near-duplicates
  (cf-05/cf-06, eg-05/eg-06, rw-05/rw-06) and deliberate distractors (cf-16…cf-22, eg-17…eg-22,
  rw-16…rw-21). It is realistic enough to be diagnostic and small enough to be inspected, and it is
  not a sample of real traffic.
- **Questions were calibrated** so that each is answerable from the corpus and so that the pipeline
  — not raw overlap — finds it. That is the intended purpose of a discriminative benchmark, and it
  is also a degree of freedom: a different author would have produced a different set. The
  mechanical paraphrase rule (§2.1) and the negative control are the guards against that freedom
  becoming self-serving.
- **The stub answerer is a policy, not a model.** Citation metrics measure whether the retrieval
  put *acceptable* claims in front of an answerer that cites sloppily in 40% of cases; they do not
  measure whether a real model would answer correctly.
- **Citations are verified for existence, not support.** `RAGService` checks that a cited id was
  retrieved. It does not check that the claim entails the sentence. That gap (R9 in the audit) is
  open and this harness does not close it.
- **No latency, cost or concurrency is measured.**

---

## 9. What would make this evidence rather than a well-built exercise

1. Run the harness against the **real** `EmbeddingClient` and real Qdrant/Neo4j, on a corpus of
   ≥ 500 claims, so the dense arm is a trained encoder and the lexical arm is Lucene.
2. Grow the question set to ≥ 150 with a second author who does not see the pipeline's behaviour,
   and report confidence intervals rather than point estimates.
3. Add a **citation-support** check (R9): does the cited claim entail the sentence it is attached
   to. Citation precision as computed here is an existence test.
4. Wire `python eval/run_eval.py --baseline term-overlap` into CI next to the existing
   `--strict` step, so the control runs on every push (it currently does not — see the README's
   known issues).
5. Decide what the graph arm is for. On this evidence it is not earning its weight.

---

## Appendix — files

| file | role |
|---|---|
| `eval/golden/corpus.jsonl` | 65 claims, 3 rabbit holes, with `edges` (contradicts/supports) |
| `eval/golden/qa.jsonl` | 42 questions; `paraphrase`, `style`, `note` on each |
| `eval/harness.py` | in-memory stores, BM25, LSA surrogate, ablation switches, stub answerer |
| `eval/baselines.py` | the trivial term-overlap ranker (the negative control) |
| `eval/metrics.py` | recall@k, MRR, nDCG@k, citation precision/recall, groundedness, refusal |
| `eval/run_eval.py` | CLI, floors, gate, negative control, diagnostics |
| `eval/results.json` | machine-readable output of the last run |
| `eval/tests/` | tests for the metrics, the harness, the runner and the control |
