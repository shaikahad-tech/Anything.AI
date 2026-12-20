"""
Extraction worker tests — provenance, deterministic IDs, chunking and clamping.

The provenance guarantee is the point of this file: a claim whose quoted span
cannot be found in the source text is fabricated and must be dropped. These are
the pure helpers, so no Celery, Neo4j or Qdrant is touched.

Each test names the defect it protects against.
"""

from __future__ import annotations

import uuid

import pytest

from workers.tasks.extraction import (
    CHUNK_CHARS,
    CHUNK_OVERLAP,
    MIN_SPAN_CHARS,
    _chunk_text,
    _clamp,
    _entities_for_label,
    _locate_span,
    _norm,
    _stable_claim_id,
    _type_matches,
)

# ---------------------------------------------------------------------------
# _locate_span — the provenance guarantee
# ---------------------------------------------------------------------------


def test_locate_span_finds_an_exact_span():
    """
    Guards offsets that are computed rather than trusted: the returned offsets
    must point at exactly the quoted text in the chunk.
    """
    chunk = "The regulator blocked the merger on antitrust grounds."
    span = "blocked the merger"

    found = _locate_span(chunk, span, 0)

    assert found is not None
    start, end = found
    assert chunk[start:end] == span


def test_locate_span_adds_the_chunk_offset():
    """
    Guards chunk-relative offsets being written as absolute source offsets, which
    made every quote after the first chunk point at the wrong place.
    """
    chunk = "second chunk text with a quote inside it"
    found = _locate_span(chunk, "a quote inside", 2000)

    assert found == (
        2000 + chunk.index("a quote inside"),
        2000 + chunk.index("a quote inside") + len("a quote inside"),
    )


def test_locate_span_finds_a_whitespace_normalised_span():
    """
    Guards a false negative that would discard good claims: models routinely
    normalise spacing and case when quoting, so the fallback must match on
    whitespace-insensitive, case-insensitive terms.
    """
    chunk = "The regulator\nblocked   the merger\tin March."
    found = _locate_span(chunk, "regulator blocked the merger", 0)

    assert found is not None
    start, end = found
    assert _norm(chunk[start:end]) == _norm("regulator blocked the merger")


def test_locate_span_returns_none_for_a_fabricated_span():
    """
    Guards the decorative provenance invariant: the old code only checked that
    source_span_text was non-empty, so a hallucinated quote was persisted as if
    it traced back to the source. A span that is genuinely absent must return
    None so the claim can be dropped.
    """
    chunk = "The regulator blocked the merger on antitrust grounds."

    assert _locate_span(chunk, "the merger was approved unanimously", 0) is None
    assert _locate_span(chunk, "a completely different sentence", 0) is None


def test_locate_span_returns_none_for_a_reordered_span():
    """
    Guards against a fuzzy match that accepts words out of order: a quote whose
    words exist in the chunk but in a different order is still fabricated.
    """
    chunk = "the regulator blocked the merger"
    assert _locate_span(chunk, "the merger blocked the regulator", 0) is None


@pytest.mark.parametrize("short", ["", "   ", "short", "x" * (MIN_SPAN_CHARS - 1)])
def test_locate_span_rejects_spans_below_the_minimum_length(short):
    """
    Guards trivially short quotes that would match almost anywhere and prove
    nothing about provenance.
    """
    assert _locate_span("short span text goes here", short, 0) is None


def test_locate_span_accepts_a_span_of_exactly_the_minimum_length():
    """
    Guards an off-by-one in the length floor that would silently drop legitimate
    short-but-verifiable claims.
    """
    span = "x" * MIN_SPAN_CHARS
    assert _locate_span(f"prefix {span} suffix", span, 0) is not None


def test_locate_span_handles_none_span():
    """
    Guards a null span from the model taking down the whole chunk instead of
    dropping one claim.
    """
    assert _locate_span("some chunk text", None, 0) is None


def test_locate_span_does_not_match_across_the_chunk_boundary():
    """
    Guards a span being located in a neighbouring chunk: offsets are only valid
    within the chunk that produced the claim.
    """
    chunk = "the regulator blocked"
    assert _locate_span(chunk, "blocked the merger on antitrust grounds", 0) is None


# ---------------------------------------------------------------------------
# _stable_claim_id — idempotency
# ---------------------------------------------------------------------------


def test_stable_claim_id_is_deterministic():
    """
    Guards the duplicate-node defect: the old code minted a uuid4 per attempt, so
    every Celery retry created a twin claim that MERGE could not dedupe.
    """
    first = _stable_claim_id("src-1", 10, 20, "the merger was blocked")
    second = _stable_claim_id("src-1", 10, 20, "the merger was blocked")

    assert first == second
    assert uuid.UUID(first).version == 5


def test_stable_claim_id_ignores_whitespace_and_case_noise():
    """
    Guards near-duplicate claims: the model often re-quotes with different
    spacing or capitalisation, and those must collapse to one id, not two.
    """
    a = _stable_claim_id("src-1", 10, 20, "The  Merger\nWas Blocked")
    b = _stable_claim_id("src-1", 10, 20, "the merger was blocked")

    assert a == b


@pytest.mark.parametrize(
    ("args_a", "args_b"),
    [
        (("src-1", 0, 5, "text"), ("src-2", 0, 5, "text")),
        (("src-1", 0, 5, "text"), ("src-1", 1, 5, "text")),
        (("src-1", 0, 5, "text"), ("src-1", 0, 6, "text")),
        (("src-1", 0, 5, "text"), ("src-1", 0, 5, "different text")),
    ],
)
def test_stable_claim_id_differs_when_any_component_differs(args_a, args_b):
    """
    Guards id collisions: a different source, span or text is a different claim
    and must not overwrite another claim via MERGE.
    """
    assert _stable_claim_id(*args_a) != _stable_claim_id(*args_b)


def test_stable_claim_id_is_a_valid_uuid_string():
    """
    Guards the Neo4j write path: the id is used as a node key, so it must always
    be a canonical UUID string.
    """
    value = _stable_claim_id("src-1", 0, 5, "text")
    assert str(uuid.UUID(value)) == value


# ---------------------------------------------------------------------------
# _chunk_text
# ---------------------------------------------------------------------------


def test_chunk_text_returns_nothing_for_empty_input():
    """
    Guards an empty chunk being sent to the model, which burns a call and returns
    nothing usable.
    """
    assert _chunk_text("") == []


def test_chunk_text_returns_a_single_chunk_when_short():
    """
    Guards needless splitting of a document that already fits one window.
    """
    text = "a short document."
    assert _chunk_text(text) == [(text, 0)]


def test_chunk_text_slices_match_their_offsets():
    """
    Guards the chunk/offset contract: every returned offset must index the
    original text and reproduce the chunk exactly, or span provenance is wrong.
    """
    text = "Sentence number %d about the merger and the regulator. " * 60
    for chunk, offset in _chunk_text(text):
        assert text[offset : offset + len(chunk)] == chunk


def test_chunk_text_covers_the_whole_input():
    """
    Guards silent data loss at the tail: the last chunk must end exactly at the
    end of the input, and each chunk must start before the previous one ended, so
    no character is skipped between windows.
    """
    text = "x" * (CHUNK_CHARS * 4)
    chunks = _chunk_text(text)

    assert chunks[0][1] == 0
    last_chunk, last_offset = chunks[-1]
    assert last_offset + len(last_chunk) == len(text)

    for (_, prev_offset), (chunk, offset) in zip(chunks, chunks[1:]):
        prev_end = prev_offset + len(text[prev_offset : prev_offset + CHUNK_CHARS])
        assert offset > prev_offset, "chunks must advance"
        assert offset < prev_end, "consecutive chunks must overlap"


def test_chunk_text_respects_the_overlap_window():
    """
    Guards the overlap: it exists so a claim straddling a boundary is still
    quotable from at least one chunk. Without it, boundary claims become
    unverifiable and are dropped.
    """
    text = "y" * (CHUNK_CHARS * 3)
    chunks = _chunk_text(text)

    for (prev_chunk, prev_offset), (_, offset) in zip(chunks, chunks[1:]):
        assert prev_offset + len(prev_chunk) - offset == CHUNK_OVERLAP


@pytest.mark.parametrize("multiple", [1, 2, 3, 5])
def test_chunk_text_never_exceeds_the_window_size(multiple):
    """
    Guards a chunk larger than the configured window, which would overflow the
    extraction prompt.
    """
    text = "z" * (CHUNK_CHARS * multiple)
    assert all(len(chunk) <= CHUNK_CHARS for chunk, _ in _chunk_text(text))


def test_chunk_text_prefers_a_sentence_boundary():
    """
    Guards claims being cut mid-sentence: where a boundary is available in the
    back half of the window, the chunk must end on it.
    """
    text = "A sentence of reasonable length. " * 200
    first_chunk, _ = _chunk_text(text)[0]

    assert first_chunk.endswith(".")
    assert len(first_chunk) <= CHUNK_CHARS


# ---------------------------------------------------------------------------
# _clamp
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0.5, 0.5), ("0.5", 0.5), (0, 0.0), (1, 1.0), (0.999, 0.999)],
)
def test_clamp_passes_through_in_range_values(value, expected):
    """
    Guards in-range scores being distorted by the clamping helper.
    """
    assert _clamp(value, 0.0, 1.0, 0.9) == expected


@pytest.mark.parametrize(
    ("value", "expected"), [(5, 1.0), (1.5, 1.0), (-3, 0.0), ("2.0", 1.0), ("-0.1", 0.0)]
)
def test_clamp_bounds_out_of_range_values(value, expected):
    """
    Guards model output such as confidence 5 or -3 reaching the database, where
    it breaks score ordering and the UI's credibility bars.
    """
    assert _clamp(value, 0.0, 1.0, 0.9) == expected


@pytest.mark.parametrize("bad", [None, "", "not-a-number", [], {}, object()])
def test_clamp_falls_back_to_the_default_on_bad_input(bad):
    """
    Guards a missing or non-numeric score crashing extraction for the whole
    chunk, instead of defaulting one field.
    """
    assert _clamp(bad, 0.0, 1.0, 0.42) == 0.42


def test_clamp_does_not_clamp_the_default():
    """
    Documents that the default is returned as given: callers must pass a default
    that is already inside the bounds.
    """
    assert _clamp(None, 0.0, 1.0, 0.42) == 0.42


# ---------------------------------------------------------------------------
# Entity helpers used by the same write path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "wanted", "expected"),
    [
        ("organization", "organization", True),
        ("org", "organization", True),
        ("company", "organization", True),
        ("institution", "organization", True),
        ("event", "event", True),
        ("incident", "event", True),
        ("person", "person", True),
        ("person", "event", False),
        ("event", "person", False),
    ],
)
def test_type_matches_maps_entity_aliases(kind, wanted, expected):
    """
    Guards entity aliasing: the model emits org/company/institution for the same
    thing, and an exact-match-only mapper silently dropped most organizations.
    """
    assert _type_matches(kind, wanted) is expected


def test_entities_for_label_skips_malformed_entries():
    """
    Guards a malformed entity entry (a bare string, a missing name) crashing the
    whole entity write for a chunk.
    """
    claims = [
        {
            "id": "c1",
            "entities": [
                "not-a-dict",
                {"name": "", "type": "person"},
                {"name": "Ada", "type": "person"},
            ],
        },
        {"id": "c2", "entities": None},
    ]
    result = _entities_for_label(claims, "Person")

    assert len(result) == 1
    assert result[0]["id"] == "c1"
    assert [e["name"] for e in result[0]["entities"]] == ["Ada"]
    # Entity ids are deterministic, so a retried task merges instead of duplicating.
    assert (
        result[0]["entities"][0]["id"]
        == _entities_for_label(claims, "Person")[0]["entities"][0]["id"]
    )
