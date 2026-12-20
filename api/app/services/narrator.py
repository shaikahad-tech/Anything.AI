"""
Narrator service — documentary walkthrough and Devil's Advocate brief.

Fixes over the original:

* **The prompt no longer crashes.** ``NARRATOR_V1.format(...)`` raised
  ``KeyError: 'id'`` because the prompt body contains a literal ``[claim:{id}]``
  instruction. The templates now escape that brace; see packages/llm-prompts.
* **The model actually receives claim IDs.** The original summary passed only
  truncated claim *text*, then instructed the model to cite ``[claim:<id>]`` — an
  impossible request that guaranteed uncited output. Claims are now supplied with
  their real IDs.
* **Cost and size are bounded.** The old code serialised up to 1000 nodes into the
  prompt. The summary is now capped by claim count and token budget.
* **Both sections are labelled** as AI synthesis in the returned text itself, not
  only in the prompt.
"""

from __future__ import annotations

import json

import structlog

from app.services.graph import GraphService
from rhm_llm_client import ChatClient, LLMError, quality_model
from rhm_llm_prompts import DEVIL_ADVOCATE_V1, NARRATOR_V1

log = structlog.get_logger(__name__)

MAX_CLAIMS_IN_SUMMARY = 40
MAX_CONTRADICTIONS_IN_SUMMARY = 10

NARRATIVE_BANNER = "> **AI-Generated Narrative — Not a Primary Source**\n\n"
DEVIL_BANNER = "> **Devil's Advocate — Minority/Contrarian Reading**\n\n"


class NarratorService:
    def __init__(self, chat: ChatClient | None = None) -> None:
        self._chat = chat or ChatClient()
        self._graph = GraphService()

    async def generate_narrative(self, rabbit_hole_id: str, topic: str) -> str:
        graph = await self._graph.get_react_flow_graph(rabbit_hole_id)
        contradictions = await self._graph.get_contradictions(rabbit_hole_id)

        claims = [
            n for n in graph.nodes if n.data.node_type.value == "Claim"
        ][:MAX_CLAIMS_IN_SUMMARY]

        summary = {
            "topic": topic,
            "node_count": graph.node_count,
            "edge_count": graph.edge_count,
            "node_types": _count_node_types(graph.nodes),
            # Real IDs, so the model can actually cite.
            "claims": [
                {
                    "id": c.data.properties.get("id") or c.id,
                    "text": c.data.label,
                    "confidence": c.data.confidence,
                }
                for c in claims
            ],
            "contradictions": [
                {
                    "claim_a": p.claim_a_text[:160],
                    "claim_b": p.claim_b_text[:160],
                    "confidence": p.confidence,
                    "rationale": p.llm_rationale[:240],
                }
                for p in contradictions.pairs[:MAX_CONTRADICTIONS_IN_SUMMARY]
            ],
            "truncated": graph.truncated,
        }

        prompt = NARRATOR_V1.format(
            topic=topic,
            graph_summary_json=json.dumps(summary, indent=2),
        )

        completion = await self._chat.complete(
            system=(
                "You are a documentary narrator. Produce grounded synthesis with "
                "explicit uncertainty. Cite claim IDs exactly as [claim:<id>] using "
                "only the IDs supplied. Never present a contested claim as settled."
            ),
            messages=[{"role": "user", "content": prompt}],
            model=quality_model(),
            max_tokens=2048,
            temperature=0.4,
        )
        log.info(
            "narrator.generated",
            rabbit_hole_id=rabbit_hole_id,
            cost_usd=round(completion.cost_usd, 6),
        )
        return NARRATIVE_BANNER + completion.text.strip()

    async def generate_devils_advocate(self, rabbit_hole_id: str, topic: str) -> str:
        contradictions = await self._graph.get_contradictions(rabbit_hole_id)

        if not contradictions.pairs:
            return (
                DEVIL_BANNER
                + "No contradictions were found in this rabbit hole. A Devil's "
                "Advocate brief needs at least one genuinely contested claim — "
                "widen the source set or crawl deeper, then try again."
            )

        mainstream_parts: list[str] = []
        minority_claims: list[dict[str, object]] = []

        for pair in contradictions.pairs[:MAX_CONTRADICTIONS_IN_SUMMARY]:
            cred_a = pair.source_a.credibility_score
            cred_b = pair.source_b.credibility_score
            cred_a = 0.5 if cred_a is None else cred_a
            cred_b = 0.5 if cred_b is None else cred_b

            if cred_a >= cred_b:
                mainstream_parts.append(pair.claim_a_text)
                minority_claims.append(
                    {"id": pair.claim_b_id, "text": pair.claim_b_text, "source": pair.source_b.url}
                )
            else:
                mainstream_parts.append(pair.claim_b_text)
                minority_claims.append(
                    {"id": pair.claim_a_id, "text": pair.claim_a_text, "source": pair.source_a.url}
                )

        prompt = DEVIL_ADVOCATE_V1.format(
            topic=topic,
            mainstream_summary=" ".join(mainstream_parts[:3]),
            minority_claims_json=json.dumps(minority_claims, indent=2),
        )

        try:
            completion = await self._chat.complete(
                system=(
                    "You are a Devil's Advocate analyst. Present the strongest version "
                    "of the contrarian case using only the supplied claims. Cite claim "
                    "IDs. Never assert the contrarian view is correct."
                ),
                messages=[{"role": "user", "content": prompt}],
                model=quality_model(),
                max_tokens=1536,
                temperature=0.5,
            )
        except LLMError as exc:
            log.error("narrator.devils_advocate_failed", error=str(exc))
            return DEVIL_BANNER + "The language model is unavailable right now. Try again shortly."

        return DEVIL_BANNER + completion.text.strip()


def _count_node_types(nodes) -> dict[str, int]:  # type: ignore[no-untyped-def]
    counts: dict[str, int] = {}
    for node in nodes:
        key = node.data.node_type.value
        counts[key] = counts.get(key, 0) + 1
    return counts
