"""
Shared model validation tests — request hygiene and graph serialisation.

These are the contracts the API and the workers both depend on, so a loose model
here becomes a bad database row or a broken frontend payload downstream.

Each test names the defect it protects against.
"""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from rhm_shared_types.models import (
    ChatMessage,
    ChatRequest,
    Citation,
    EdgeType,
    GraphEdge,
    GraphNode,
    GraphNodeData,
    GraphResponse,
    NodeLabel,
    RabbitHoleCreate,
    SourceResponse,
    SourceType,
)

# ---------------------------------------------------------------------------
# RabbitHoleCreate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  the merger  ", "the merger"),
        ("\ttabs and newlines\n", "tabs and newlines"),
        ("already clean", "already clean"),
    ],
)
def test_topic_is_stripped(raw, expected):
    """
    Guards untidy topics: leading/trailing whitespace used to be stored and then
    used verbatim as a search query, producing duplicate rabbit holes that differ
    only by a space.
    """
    assert RabbitHoleCreate(topic=raw).topic == expected


@pytest.mark.parametrize("blank", ["   ", "\n\n", "  \t  ", " " * 20])
def test_whitespace_only_topic_is_rejected(blank):
    """
    Guards the blank-topic hole: a topic of spaces passed the old length check
    and created an empty research job that burned crawl budget for nothing.
    """
    with pytest.raises(ValidationError) as excinfo:
        RabbitHoleCreate(topic=blank)
    assert "must not be blank" in str(excinfo.value)


@pytest.mark.parametrize("short", ["", "a"])
def test_topic_shorter_than_two_characters_is_rejected(short):
    """
    Guards degenerate queries: a one-character topic cannot be researched and
    must be refused at the edge, not deep inside a worker.
    """
    with pytest.raises(ValidationError):
        RabbitHoleCreate(topic=short)


def test_topic_longer_than_500_characters_is_rejected():
    """
    Guards unbounded input reaching the LLM prompt and the search provider.
    """
    with pytest.raises(ValidationError):
        RabbitHoleCreate(topic="x" * 501)
    assert RabbitHoleCreate(topic="x" * 500).topic == "x" * 500


@pytest.mark.parametrize("raw", [" a ", "x", "  ", "\t\n"])
def test_topic_bounds_apply_after_stripping(raw):
    """
    Guards a real defect: the length constraints used to run BEFORE the
    stripping validator, so " a " satisfied min_length=2 and was then stored as
    the one-character topic "a". The validator now runs in mode="before", so the
    bounds are applied to the stripped value.
    """
    with pytest.raises(ValidationError):
        RabbitHoleCreate(topic=raw)


def test_topic_is_stripped_before_being_stored():
    assert RabbitHoleCreate(topic="  sleep science  ").topic == "sleep science"


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_depth_within_bounds_is_accepted(depth):
    """
    Guards the crawl-depth contract: 1-3 is the supported range and must stay
    accepted.
    """
    assert RabbitHoleCreate(topic="topic", depth=depth).depth == depth


@pytest.mark.parametrize("depth", [0, -1, 4, 99])
def test_depth_outside_bounds_is_rejected(depth):
    """
    Guards runaway crawls: an unbounded depth turns one request into an
    exponential fan-out of fetches and model calls.
    """
    with pytest.raises(ValidationError):
        RabbitHoleCreate(topic="topic", depth=depth)


def test_source_types_default_and_validation():
    """
    Guards an empty source list (a job with nothing to fetch) and unsupported
    source types slipping through as free text.
    """
    assert RabbitHoleCreate(topic="topic").source_types == [SourceType.ARTICLE]
    with pytest.raises(ValidationError):
        RabbitHoleCreate(topic="topic", source_types=[])
    with pytest.raises(ValidationError):
        RabbitHoleCreate(topic="topic", source_types=["tiktok"])
    assert RabbitHoleCreate(topic="topic", source_types=["paper"]).source_types == [
        SourceType.PAPER
    ]


# ---------------------------------------------------------------------------
# Graph models
# ---------------------------------------------------------------------------


def build_graph() -> GraphResponse:
    return GraphResponse(
        nodes=[
            GraphNode(
                id="1",
                type="claimNode",
                data=GraphNodeData(
                    label="a claim",
                    node_type=NodeLabel.CLAIM,
                    properties={"text": "a claim"},
                    credibility_score=0.5,
                ),
                position={"x": 1.0, "y": 2.0},
            ),
            GraphNode(
                id="2",
                type="sourceNode",
                data=GraphNodeData(label="a source", node_type=NodeLabel.SOURCE),
            ),
        ],
        edges=[
            GraphEdge(
                id="e1",
                source="2",
                target="1",
                type="support",
                data={"confidence": 0.9},
            )
        ],
        node_count=2,
        edge_count=1,
        truncated=True,
    )


def test_graph_response_round_trips_through_dicts():
    """
    Guards serialisation drift: the graph response is built in the API, cached,
    and re-read in tests and exports. A dict round-trip must be lossless,
    including the ``truncated`` flag that tells the UI the graph was clipped.
    """
    original = build_graph()
    dumped = original.model_dump()
    restored = GraphResponse(**dumped)

    assert restored == original
    assert restored.truncated is True
    assert restored.node_count == 2
    assert restored.edge_count == 1
    assert restored.nodes[0].data.node_type is NodeLabel.CLAIM


def test_graph_response_round_trips_through_json():
    """
    Guards the wire format: a JSON round-trip must preserve enum values as their
    Neo4j label strings, which is what the frontend switches on.
    """
    original = build_graph()
    payload = original.model_dump_json()
    restored = GraphResponse.model_validate_json(payload)

    assert restored == original
    assert '"node_type":"Claim"' in payload


def test_graph_defaults_are_empty_not_none():
    """
    Guards a None where a list is expected: an empty graph must serialise as
    ``[]``, because the frontend maps over these fields unconditionally.
    """
    empty = GraphResponse()
    assert empty.nodes == []
    assert empty.edges == []
    assert empty.truncated is False
    assert GraphNodeData(label="x", node_type=NodeLabel.TOPIC).properties == {}
    assert GraphEdge(id="e", source="a", target="b").type == "default"
    assert GraphEdge(id="e", source="a", target="b").animated is False


def test_graph_node_rejects_unknown_node_type():
    """
    Guards label drift: the node type must be one of the Neo4j labels, so a
    typo in the mapper is a test failure rather than a broken node in the UI.
    """
    with pytest.raises(ValidationError):
        GraphNodeData(label="x", node_type="ClaimNode")
    with pytest.raises(ValidationError):
        GraphNodeData(label="x", node_type="claim")


def test_enum_values_match_the_neo4j_names():
    """
    Guards the enum-to-Cypher contract that the injection guards depend on:
    NodeLabel values are the exact label strings, EdgeType values the exact
    relationship types.
    """
    assert NodeLabel.CLAIM.value == "Claim"
    assert NodeLabel.ORGANIZATION.value == "Organization"
    assert EdgeType.CONTAINS_CLAIM.value == "CONTAINS_CLAIM"
    assert EdgeType.PRECEDES.value == "PRECEDES"


# ---------------------------------------------------------------------------
# Chat models
# ---------------------------------------------------------------------------


def test_chat_request_caps_history_at_twenty_turns():
    """
    Guards unbounded prompt growth: history was previously forwarded in full, so
    a long conversation eventually exceeded the model context and every request
    failed.
    """
    twenty = [{"role": "user", "content": f"turn {i}"} for i in range(20)]
    assert len(ChatRequest(rabbit_hole_id=uuid.uuid4(), message="q", history=twenty).history) == 20

    with pytest.raises(ValidationError):
        ChatRequest(rabbit_hole_id=uuid.uuid4(), message="q", history=[*twenty, twenty[0]])


@pytest.mark.parametrize("message", ["", "x" * 4001])
def test_chat_message_length_bounds(message):
    """
    Guards empty questions (a wasted retrieval and model call) and oversized
    ones (a prompt that cannot fit the context window).
    """
    with pytest.raises(ValidationError):
        ChatRequest(rabbit_hole_id=uuid.uuid4(), message=message)


@pytest.mark.parametrize("role", ["system", "tool", "", "USER"])
def test_chat_history_role_is_restricted(role):
    """
    Guards prompt injection through the history channel: only user and assistant
    turns may be replayed, so a caller cannot inject a system message.
    """
    with pytest.raises(ValidationError):
        ChatMessage(role=role, content="hello")


def test_chat_request_requires_a_uuid_rabbit_hole():
    """
    Guards a free-text rabbit hole id reaching the graph layer, where it would
    become a query parameter that matches nothing.
    """
    with pytest.raises(ValidationError):
        ChatRequest(rabbit_hole_id="not-a-uuid", message="q")


def test_citation_requires_an_explicit_verdict():
    """
    Guards the citation contract: ``verified`` has no default, so a citation
    cannot be constructed without deciding whether it checks out.
    """
    with pytest.raises(ValidationError):
        Citation(claim_id="c1")
    assert Citation(claim_id="c1", verified=False).source_url is None


def test_source_response_source_type_is_constrained_to_the_enum():
    """
    Guards a defect: ``source_type`` was a free string, so any extractor or LLM
    value reached the client unchecked. It is now the SourceType enum, with an
    unknown stored value degrading to "article" rather than failing mid-response.
    """
    source = SourceResponse(id=uuid.uuid4(), url="https://x", source_type="paper")
    assert source.source_type is SourceType.PAPER
    assert SourceResponse(id=uuid.uuid4(), url="https://x").source_type is SourceType.ARTICLE
    assert (
        SourceResponse(id=uuid.uuid4(), url="https://x", source_type="blog").source_type
        is SourceType.ARTICLE
    )


def test_source_response_requires_a_uuid_id():
    """
    Guards a malformed source id reaching the client: the graph layer already
    filters these out, and the model is the last line of defence.
    """
    with pytest.raises(ValidationError):
        SourceResponse(id="not-a-uuid", url="https://x")
