"""
RAG service — retrieve grounded evidence, generate an answer, verify citations.

What changed from the original, and why:

* **Tenant scoping is enforced here, not assumed.** The old service accepted a
  ``user_id`` and never read it, so any authenticated caller could chat over any
  rabbit hole by guessing a UUID.
* **Citations are verified after generation.** The model is told to cite
  ``[claim:ID]``; we then parse the answer and check every ID against the set we
  actually retrieved. Unverifiable citations are reported as such rather than
  silently returned as fact.
* **``claim_ids`` means "claims the answer cited"**, not "everything retrieved".
  The old field returned all ten retrieved IDs regardless of use.
* **The LLM is optional at import time.** A missing key degrades to an explicit,
  actionable error instead of a stack trace on first request.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

import structlog

from app.services.retrieval import ClaimRetriever, RetrievedClaim
from rhm_llm_client import ChatClient, LLMError, LLMNotConfigured, quality_model
from rhm_shared_types.models import (
    ChatRequest,
    ChatResponse,
    Citation,
    SourceResponse,
    SourceType,
)

log = structlog.get_logger(__name__)

# [claim:abc-123] or [claim:abc-123,def-456]
CITATION_RE = re.compile(r"\[claim:([^\]\s]+)\]")

SYSTEM_PROMPT = """\
You are a research assistant answering strictly from the supplied evidence.

Rules:
1. Every factual assertion must carry the claim ID it came from, written exactly
   as [claim:<id>] using only IDs present in the evidence. Never invent an ID.
2. If two pieces of evidence disagree, say so explicitly and name both sides.
   Never flatten a disagreement into a single confident statement.
3. Never present a contested claim as settled fact.
4. If the evidence does not answer the question, say so plainly and stop. Do not
   fill the gap with general knowledge.
5. Be concise. Two to five short paragraphs, or a short list when enumerating.
6. Distinguish source credibility when it is provided and relevant.

You may use the phrase "the evidence does not cover this" freely. That is a good
answer, not a failure.
"""

NO_EVIDENCE_ANSWER = (
    "This rabbit hole does not contain evidence that answers that question. "
    "Try a different phrasing, expand the graph from a related node, or run a "
    "deeper crawl on the topic."
)


@dataclass(slots=True)
class RAGDeps:
    """Everything the service needs, injected so tests can substitute fakes."""

    retriever: ClaimRetriever
    chat: ChatClient


class RAGService:
    def __init__(self, deps: RAGDeps) -> None:
        self._deps = deps

    async def answer(
        self,
        request: ChatRequest,
        *,
        rabbit_hole_id: uuid.UUID,
    ) -> ChatResponse:
        """
        ``rabbit_hole_id`` is passed separately from ``request`` on purpose: the
        router resolves it against the caller's ownership first, so the service
        never trusts an ID straight off the wire.
        """
        conversation_id = request.conversation_id or uuid.uuid4()
        rh_id = str(rabbit_hole_id)

        claims = await self._deps.retriever.retrieve(rh_id, request.message)
        if not claims:
            return ChatResponse(
                answer=NO_EVIDENCE_ANSWER,
                sources=[],
                claim_ids=[],
                conversation_id=conversation_id,
                citations=[],
            )

        evidence = self._build_evidence(claims)
        messages = self._build_messages(request, evidence)

        try:
            completion = await self._deps.chat.complete(
                system=SYSTEM_PROMPT,
                messages=messages,
                model=quality_model(),
                max_tokens=1024,
                temperature=0.1,
            )
        except LLMNotConfigured as exc:
            log.error("rag.llm_not_configured", error=str(exc))
            raise
        except LLMError as exc:
            log.error("rag.generation_failed", error=str(exc))
            # Degrade to the evidence itself rather than a 500. The user still
            # gets something truthful and clearly labelled.
            return ChatResponse(
                answer=(
                    "The language model is unavailable right now, so here is the "
                    "raw evidence retrieved for your question:\n\n"
                    + "\n".join(f"- [{c.claim_id}] {c.text} ({c.source_url})" for c in claims[:5])
                ),
                sources=self._dedupe_sources(claims),
                claim_ids=[c.claim_id for c in claims[:5]],
                conversation_id=conversation_id,
                citations=[
                    Citation(claim_id=c.claim_id, verified=True, source_url=c.source_url)
                    for c in claims[:5]
                ],
            )

        answer_text = completion.text.strip()
        cited, citations = self._verify_citations(answer_text, claims)

        log.info(
            "rag.answered",
            rabbit_hole_id=rh_id,
            retrieved=len(claims),
            cited=len(cited),
            unverified=sum(1 for c in citations if not c.verified),
            cost_usd=round(completion.cost_usd, 6),
        )

        return ChatResponse(
            answer=answer_text,
            sources=self._dedupe_sources(claims),
            claim_ids=cited,
            conversation_id=conversation_id,
            citations=citations,
        )

    # ------------------------------------------------------------------
    # Prompt assembly
    # ------------------------------------------------------------------

    @staticmethod
    def _build_evidence(claims: list[RetrievedClaim]) -> str:
        parts: list[str] = []
        for claim in claims:
            credibility = (
                f", credibility {claim.credibility_score:.2f}"
                if claim.credibility_score is not None
                else ""
            )
            parts.append(
                f"[claim:{claim.claim_id}]\n"
                f"Claim: {claim.text}\n"
                f"Source: {claim.source_title or claim.source_url} "
                f"({claim.source_url}, type: {claim.source_type}{credibility})"
            )
        return "\n\n".join(parts)

    @staticmethod
    def _build_messages(request: ChatRequest, evidence: str) -> list[dict[str, str]]:
        messages: list[dict[str, str]] = []
        for turn in request.history[-8:]:
            messages.append({"role": turn.role, "content": turn.content})
        messages.append(
            {
                "role": "user",
                "content": (
                    f"Question: {request.message}\n\n"
                    f"Evidence from the knowledge graph:\n\n{evidence}"
                ),
            }
        )
        return messages

    # ------------------------------------------------------------------
    # Citation verification
    # ------------------------------------------------------------------

    @staticmethod
    def _verify_citations(
        answer: str, claims: list[RetrievedClaim]
    ) -> tuple[list[str], list[Citation]]:
        """
        Parse cited IDs out of the answer and check them against retrieval.

        A cited ID that was never retrieved is a hallucination — it is surfaced
        with ``verified=False`` rather than dropped, so the caller can show it and
        so it shows up in metrics.
        """
        by_id = {c.claim_id: c for c in claims}
        seen: list[str] = []
        citations: list[Citation] = []

        for match in CITATION_RE.finditer(answer):
            for raw_id in match.group(1).split(","):
                claim_id = raw_id.strip()
                if not claim_id or claim_id in seen:
                    continue
                seen.append(claim_id)
                found = by_id.get(claim_id)
                citations.append(
                    Citation(
                        claim_id=claim_id,
                        verified=found is not None,
                        source_url=found.source_url if found else None,
                    )
                )

        return seen, citations

    @staticmethod
    def _dedupe_sources(claims: list[RetrievedClaim]) -> list[SourceResponse]:
        sources: list[SourceResponse] = []
        seen: set[str] = set()
        for claim in claims:
            if claim.source_id in seen:
                continue
            seen.add(claim.source_id)
            try:
                source_uuid = uuid.UUID(claim.source_id)
            except (ValueError, AttributeError, TypeError):
                # A malformed source id must not take down the whole answer.
                log.warning("rag.bad_source_id", source_id=claim.source_id)
                continue
            try:
                claim_type = SourceType(claim.source_type)
            except ValueError:
                claim_type = SourceType.ARTICLE
            sources.append(
                SourceResponse(
                    id=source_uuid,
                    url=claim.source_url,
                    source_type=claim_type,
                    title=claim.source_title,
                    credibility_score=claim.credibility_score,
                )
            )
        return sources
