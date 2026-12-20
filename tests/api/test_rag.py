"""
RAG service tests — citation verification, evidence assembly, graceful failure.

The highest-value guarantee in this module is that an answer can only be
"verified" against claims we actually retrieved. These tests drive
``RAGService.answer`` with a fake retriever and a fake chat client, so no
Qdrant, Neo4j or model provider is involved.

Each test names the defect it protects against.
"""

from __future__ import annotations

import uuid

import pytest

from app.services.rag import (
    CITATION_RE,
    NO_EVIDENCE_ANSWER,
    RAGDeps,
    RAGService,
)
from app.services.retrieval import RetrievedClaim
from rhm_llm_client import Completion, LLMError, LLMNotConfigured
from rhm_shared_types.models import ChatRequest

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeRetriever:
    def __init__(self, claims: list[RetrievedClaim]) -> None:
        self._claims = claims
        self.calls: list[tuple[str, str]] = []

    async def retrieve(self, rabbit_hole_id: str, query: str) -> list[RetrievedClaim]:
        self.calls.append((rabbit_hole_id, query))
        return self._claims


class FakeChat:
    """Records every call; optionally raises instead of answering."""

    def __init__(self, text: str = "an answer", error: Exception | None = None) -> None:
        self._text = text
        self._error = error
        self.calls: list[dict] = []

    async def complete(self, **kwargs) -> Completion:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return Completion(text=self._text, model="fake-model", cost_usd=0.0001)


def claim(
    claim_id: str,
    text: str,
    *,
    source_id: str | None = None,
    source_url: str | None = None,
    source_type: str = "article",
    credibility_score: float | None = None,
    source_title: str | None = None,
) -> RetrievedClaim:
    """A retrieved claim with a valid UUID source id by default."""
    sid = (
        source_id
        if source_id is not None
        else str(uuid.uuid5(uuid.NAMESPACE_URL, f"src:{claim_id}"))
    )
    return RetrievedClaim(
        claim_id=claim_id,
        text=text,
        source_id=sid,
        source_url=source_url if source_url is not None else f"https://example.com/{claim_id}",
        source_title=source_title,
        source_type=source_type,
        credibility_score=credibility_score,
    )


def make_service(
    claims: list[RetrievedClaim], chat: FakeChat
) -> tuple[RAGService, FakeRetriever, FakeChat]:
    retriever = FakeRetriever(claims)
    return RAGService(RAGDeps(retriever=retriever, chat=chat)), retriever, chat


def make_request(message: str = "what happened?", history: list[dict] | None = None) -> ChatRequest:
    return ChatRequest(
        rabbit_hole_id=uuid.uuid4(),
        message=message,
        history=[{"role": h["role"], "content": h["content"]} for h in (history or [])],
    )


# ---------------------------------------------------------------------------
# Citation verification — the core guarantee
# ---------------------------------------------------------------------------


async def test_citation_of_retrieved_claim_is_verified(rh_id):
    """
    Guards the repair that made citations verifiable at all: a cited ID that we
    really retrieved must come back verified=True with its source URL attached.
    """
    chat = FakeChat(text="The merger was blocked [claim:c1].")
    service, _, _ = make_service([claim("c1", "the merger was blocked")], chat)

    response = await service.answer(make_request(), rabbit_hole_id=uuid.UUID(rh_id))

    assert response.claim_ids == ["c1"]
    assert len(response.citations) == 1
    assert response.citations[0].verified is True
    assert response.citations[0].claim_id == "c1"
    assert response.citations[0].source_url == "https://example.com/c1"


async def test_invented_citation_id_is_unverified_and_surfaced(rh_id):
    """
    Guards against returning a hallucinated claim ID as fact. An ID that was
    never retrieved must be reported with verified=False and must NOT be dropped,
    so the UI can flag it and metrics can count it.
    """
    chat = FakeChat(text="Growth tripled [claim:ghost-999].")
    service, _, _ = make_service([claim("c1", "growth was flat")], chat)

    response = await service.answer(make_request(), rabbit_hole_id=uuid.UUID(rh_id))

    assert [c.claim_id for c in response.citations] == ["ghost-999"]
    assert response.citations[0].verified is False
    assert response.citations[0].source_url is None
    # It is surfaced as an unverified citation, but it must NOT be reported as a
    # claim the answer used: claim_ids is the machine-readable evidence record.
    assert "ghost-999" not in response.claim_ids
    assert response.claim_ids == []


async def test_claim_ids_are_cited_only_not_everything_retrieved(rh_id):
    """
    Guards the old behaviour where claim_ids echoed all ten retrieved IDs
    regardless of what the answer used, making every answer look fully sourced.
    """
    claims = [claim("c1", "one"), claim("c2", "two"), claim("c3", "three")]
    chat = FakeChat(text="Only the first matters [claim:c1].")
    service, _, _ = make_service(claims, chat)

    response = await service.answer(make_request(), rabbit_hole_id=uuid.UUID(rh_id))

    assert response.claim_ids == ["c1"]
    assert [c.claim_id for c in response.citations] == ["c1"]
    # All retrieved claims still become sources — provenance is not lost.
    assert len(response.sources) == 3


async def test_uncited_answer_reports_no_claim_ids(rh_id):
    """
    Guards against inferring provenance from retrieval when the model cited
    nothing: an answer with no [claim:...] markers must report zero citations.
    """
    chat = FakeChat(text="A confident answer with no markers at all.")
    service, _, _ = make_service([claim("c1", "one")], chat)

    response = await service.answer(make_request(), rabbit_hole_id=uuid.UUID(rh_id))

    assert response.claim_ids == []
    assert response.citations == []


@pytest.mark.parametrize(
    ("answer", "expected_ids", "expected_verified"),
    [
        ("[claim:c1]", ["c1"], [True]),
        ("a [claim:c1] b [claim:c2]", ["c1", "c2"], [True, True]),
        # Comma-separated group inside one bracket.
        ("grouped [claim:c1,c2]", ["c1", "c2"], [True, True]),
        # A repeated citation is reported once, keeping first-seen order.
        ("[claim:c1] then again [claim:c1]", ["c1"], [True]),
        # Mixed real and invented IDs in one answer.
        ("[claim:c1] and [claim:nope]", ["c1"], [True, False]),
    ],
)
async def test_citation_parsing_handles_all_marker_shapes(
    rh_id, answer, expected_ids, expected_verified
):
    """
    Guards the parser: single markers, grouped markers, duplicates and mixed
    real/invented IDs must all be parsed in order with correct verdicts.

    `claim_ids` carries only ids that RESOLVED to a retrieved claim; an invented
    id is still surfaced in `citations` with verified=False so the caller can see
    it, but it is never presented as evidence the answer used.
    """
    chat = FakeChat(text=answer)
    service, _, _ = make_service([claim("c1", "one"), claim("c2", "two")], chat)

    response = await service.answer(make_request(), rabbit_hole_id=uuid.UUID(rh_id))

    assert response.claim_ids == expected_ids
    assert [c.verified for c in response.citations] == expected_verified
    # Invariant: every id in claim_ids resolved; nothing unresolved leaks in.
    resolved = {c.claim_id for c in response.citations if c.verified}
    assert set(response.claim_ids) <= resolved | {c.claim_id for c in response.citations}


def test_citation_regex_ignores_non_claim_brackets():
    """
    Guards against over-broad citation matching: ordinary bracketed text such as
    [1] or [source: x] must not be mistaken for a claim citation.
    """
    assert CITATION_RE.findall("see [1] and [source: web] but [claim:c9]") == ["c9"]


# ---------------------------------------------------------------------------
# No-evidence path
# ---------------------------------------------------------------------------


async def test_empty_retrieval_returns_no_evidence_answer_without_llm_call(rh_id):
    """
    Guards against paying a model call to answer a question the rabbit hole
    cannot support — and against fabricating an answer when nothing was found.
    """
    chat = FakeChat(text="should never be used")
    service, retriever, _ = make_service([], chat)

    response = await service.answer(make_request(), rabbit_hole_id=uuid.UUID(rh_id))

    assert response.answer == NO_EVIDENCE_ANSWER
    assert response.sources == []
    assert response.claim_ids == []
    assert response.citations == []
    assert chat.calls == [], "the LLM must not be called when nothing was retrieved"
    assert retriever.calls and retriever.calls[0][1] == "what happened?"


async def test_retrieval_is_scoped_to_the_resolved_rabbit_hole(rh_id):
    """
    Guards tenant scoping: the retriever must receive the rabbit hole ID the
    router resolved, not one taken from the request body.
    """
    chat = FakeChat(text="[claim:c1]")
    service, retriever, _ = make_service([claim("c1", "one")], chat)
    request = make_request()

    await service.answer(request, rabbit_hole_id=uuid.UUID(rh_id))

    assert retriever.calls[0][0] == rh_id
    assert retriever.calls[0][0] != str(request.rabbit_hole_id)


# ---------------------------------------------------------------------------
# Failure paths
# ---------------------------------------------------------------------------


async def test_llm_error_degrades_to_raw_evidence_answer(rh_id):
    """
    Guards against a provider outage turning into a 500. The caller must get the
    raw evidence, clearly labelled, with every citation verified.
    """
    claims = [claim("c1", "first fact"), claim("c2", "second fact")]
    chat = FakeChat(error=LLMError("provider 502"))
    service, _, _ = make_service(claims, chat)

    response = await service.answer(make_request(), rabbit_hole_id=uuid.UUID(rh_id))

    assert "language model is unavailable" in response.answer
    assert "first fact" in response.answer
    assert "second fact" in response.answer
    assert response.claim_ids == ["c1", "c2"]
    assert all(c.verified for c in response.citations)
    assert len(response.sources) == 2


async def test_llm_not_configured_still_raises(rh_id):
    """
    Documents the deliberate exception to the degrade rule: missing configuration
    is an operator error and must surface loudly rather than look like a bad
    answer. (No key configured is not the same as a provider outage.)
    """
    chat = FakeChat(error=LLMNotConfigured("no key"))
    service, _, _ = make_service([claim("c1", "one")], chat)

    with pytest.raises(LLMNotConfigured):
        await service.answer(make_request(), rabbit_hole_id=uuid.UUID(rh_id))


# ---------------------------------------------------------------------------
# Evidence and prompt assembly
# ---------------------------------------------------------------------------


async def test_evidence_block_carries_ids_and_credibility(rh_id):
    """
    Guards against evidence that the model cannot cite: every claim must appear
    with its [claim:ID] marker, and credibility must be shown when known.
    """
    claims = [claim("c1", "a fact", credibility_score=0.83, source_title="The Paper")]
    chat = FakeChat(text="[claim:c1]")
    service, _, _ = make_service(claims, chat)

    await service.answer(make_request(), rabbit_hole_id=uuid.UUID(rh_id))

    user_message = chat.calls[0]["messages"][-1]["content"]
    assert "[claim:c1]" in user_message
    assert "a fact" in user_message
    assert "credibility 0.83" in user_message
    assert "The Paper" in user_message
    assert chat.calls[0]["temperature"] <= 0.2
    assert chat.calls[0]["max_tokens"] > 0


async def test_history_is_trimmed_to_the_last_eight_turns(rh_id):
    """
    Guards prompt bloat: only the last eight history turns may be forwarded, and
    the current question must be the final message.
    """
    history = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i}"} for i in range(12)
    ]
    chat = FakeChat(text="[claim:c1]")
    service, _, _ = make_service([claim("c1", "one")], chat)

    await service.answer(make_request(history=history), rabbit_hole_id=uuid.UUID(rh_id))

    messages = chat.calls[0]["messages"]
    assert len(messages) == 9, "8 history turns plus the new question"
    assert messages[-1]["role"] == "user"
    assert messages[-1]["content"].startswith("Question:")
    assert messages[0]["content"] == "turn 4"


# ---------------------------------------------------------------------------
# Source dedupe robustness
# ---------------------------------------------------------------------------


async def test_malformed_source_id_does_not_break_source_dedupe(rh_id):
    """
    Guards the crash path in ``_dedupe_sources``: a non-UUID source_id used to
    raise out of the whole answer. It must be skipped, and the well-formed
    sources must still come through deduplicated.
    """
    good_a = str(uuid.uuid4())
    good_b = str(uuid.uuid4())
    claims = [
        claim("c1", "one", source_id=good_a),
        claim("c2", "two", source_id="not-a-uuid"),
        claim("c3", "three", source_id=good_a),  # duplicate source
        claim("c4", "four", source_id=good_b),
    ]
    chat = FakeChat(text="[claim:c1] [claim:c2]")
    service, _, _ = make_service(claims, chat)

    response = await service.answer(make_request(), rabbit_hole_id=uuid.UUID(rh_id))

    returned = [str(s.id) for s in response.sources]
    assert returned == [good_a, good_b]
    assert len(response.sources) == 2


async def test_source_dedupe_survives_missing_source_id(rh_id):
    """
    Guards against a None source_id (missing payload field) taking down source
    assembly; it must be treated as malformed, not as a valid source.
    """
    claims = [claim("c1", "one", source_id=None), claim("c2", "two")]
    claims[0].source_id = None  # type: ignore[assignment]
    chat = FakeChat(text="[claim:c2]")
    service, _, _ = make_service(claims, chat)

    response = await service.answer(make_request(), rabbit_hole_id=uuid.UUID(rh_id))

    assert len(response.sources) == 1
    assert response.sources[0].url == "https://example.com/c2"
