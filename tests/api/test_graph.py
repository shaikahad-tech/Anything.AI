"""
Graph service tests — Cypher injection guards and None-tolerant mappers.

Labels and relationship types are interpolated into Cypher strings, so the
allowlist in ``_safe_label`` / ``_safe_rel`` is a security boundary, not a
convenience. These tests assert it fails closed on anything that is not an enum
member.

Each test names the defect it protects against.
"""

from __future__ import annotations

import uuid

import pytest

from app.services import graph as graph_mod
from app.services.graph import (
    GraphService,
    _raw_to_graph_edge,
    _raw_to_graph_node,
    _raw_to_source_response,
    _safe_label,
    _safe_rel,
)
from rhm_shared_types.models import EdgeType, NodeLabel

# Cypher fragments an attacker would try to smuggle through a label or rel type.
INJECTION_PAYLOADS = [
    "Claim) DETACH DELETE n //",
    "Claim` DETACH DELETE n //",
    "Claim) MATCH (x) DETACH DELETE x //",
    "Claim} RETURN 1 //",
    "Claim OR 1=1",
    "Claim\nDETACH DELETE n",
    "Claim; DROP CONSTRAINT x",
    "",
    "claim",  # wrong case: Neo4j labels are case-sensitive
    " Claim",
    "Unknown",
]


# ---------------------------------------------------------------------------
# Injection guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
def test_safe_label_rejects_injection_payloads(payload):
    """
    Guards the original Cypher injection hole: the code documented that labels
    came from internal enums but performed no check, so a request field passed
    straight through would execute arbitrary Cypher.
    """
    with pytest.raises(ValueError):
        _safe_label(payload)


@pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
def test_safe_rel_rejects_injection_payloads(payload):
    """
    Guards the same hole on relationship types, which are also interpolated into
    the MERGE clause of ``write_edge``.
    """
    with pytest.raises(ValueError):
        _safe_rel(payload)


@pytest.mark.parametrize("label", list(NodeLabel))
def test_safe_label_accepts_every_enum_member(label):
    """
    Guards against an over-strict allowlist that would reject legitimate labels
    and break graph reads for real data.
    """
    assert _safe_label(label) == label.value
    # The raw string form of an enum member must be accepted too.
    assert _safe_label(label.value) == label.value


@pytest.mark.parametrize("rel", list(EdgeType))
def test_safe_rel_accepts_every_enum_member(rel):
    """
    Guards against an over-strict allowlist rejecting legitimate relationship
    types such as CONTAINS_CLAIM and CITES.
    """
    assert _safe_rel(rel) == rel.value
    assert _safe_rel(rel.value) == rel.value


def test_safe_label_rejects_non_string_objects():
    """
    Guards against objects whose __str__ happens to look like a label (or an
    object whose __str__ raises) reaching the interpolator.
    """
    with pytest.raises(ValueError):
        _safe_label(object())  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        _safe_label(None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("label", "rel", "payload"),
    [
        ("Claim) DETACH DELETE n //", "CONTRADICTS", {"id": "x"}),
        (NodeLabel.CLAIM, "CONTRADICTS) DETACH DELETE n //", {"id": "x"}),
    ],
)
async def test_write_node_and_edge_refuse_before_touching_the_database(
    monkeypatch, label, rel, payload
):
    """
    Guards the ordering of validation: the guard must raise *before* any Cypher
    is built or sent, so a rejected label can never reach Neo4j.
    """
    calls: list[object] = []

    async def spy_run_query(cypher, params=None):  # pragma: no cover - must not run
        calls.append(cypher)
        return []

    monkeypatch.setattr(graph_mod, "run_query", spy_run_query)
    service = GraphService()

    if "DETACH" in str(label):
        with pytest.raises(ValueError):
            await service.write_node(label, payload)
    if "DETACH" in str(rel):
        with pytest.raises(ValueError):
            await service.write_edge("a", NodeLabel.CLAIM, "b", NodeLabel.CLAIM, rel)

    assert calls == [], "no query may be sent when the guard rejects the input"


async def test_write_node_requires_an_id_property(monkeypatch):
    """
    Guards against an upsert with no MERGE key, which would silently create
    duplicate nodes instead of updating one.
    """
    sent: list[str] = []

    async def spy_run_query(cypher, params=None):
        sent.append(cypher)
        return []

    monkeypatch.setattr(graph_mod, "run_query", spy_run_query)
    with pytest.raises(ValueError):
        await GraphService().write_node(NodeLabel.CLAIM, {"text": "no id"})
    assert sent == []


async def test_graph_read_uses_only_enum_labels_in_cypher(monkeypatch):
    """
    Guards the label-anchored read: one query per known label, each using a
    validated label literal, and never a label-less ``MATCH (n)`` full scan.
    """
    cyphers: list[str] = []

    async def fake_run_query(cypher, params=None):
        cyphers.append(cypher)
        return []

    monkeypatch.setattr(graph_mod, "run_query", fake_run_query)
    await GraphService().get_react_flow_graph("rh-1")

    node_queries = [c for c in cyphers if "MATCH (n:" in c]
    assert len(node_queries) == len(NodeLabel)
    for label in NodeLabel:
        assert any(f"MATCH (n:`{label.value}`)" in c for c in node_queries)
    # The rabbit hole filter must always be a parameter, never interpolated.
    assert all("$rabbit_hole_id" in c for c in cyphers)


# ---------------------------------------------------------------------------
# Mappers
# ---------------------------------------------------------------------------


def test_edge_mapper_survives_none_rationale():
    """
    Guards the ``None[:60]`` crash: a CONTRADICTS edge with no llm_rationale used
    to raise TypeError and abort the whole graph response.
    """
    edge = _raw_to_graph_edge(
        {
            "neo_id": 7,
            "rel_type": "CONTRADICTS",
            "source": 1,
            "target": 2,
            "props": {"llm_rationale": None, "confidence": 0.4},
        }
    )
    assert edge.label is None
    assert edge.type == "contradiction"
    assert edge.animated is True
    assert edge.id == "7"
    assert edge.data["confidence"] == 0.4


def test_edge_mapper_survives_missing_props():
    """
    Guards a contradiction edge written before the rationale property existed:
    a missing props dict must not raise.
    """
    edge = _raw_to_graph_edge({"neo_id": 1, "rel_type": "SUPPORTS", "source": 1, "target": 2})
    assert edge.label is None
    assert edge.type == "support"
    assert edge.animated is False
    assert edge.data == {}


def test_edge_mapper_truncates_long_rationale():
    """
    Guards against an unbounded rationale bloating every graph payload: the
    label is capped at 60 characters.
    """
    edge = _raw_to_graph_edge(
        {
            "neo_id": 1,
            "rel_type": "CONTRADICTS",
            "source": 1,
            "target": 2,
            "props": {"llm_rationale": "x" * 500},
        }
    )
    assert edge.label is not None
    assert len(edge.label) == 60


def test_edge_mapper_ignores_non_string_rationale():
    """
    Guards against a non-string rationale (a dict from a bad import) being
    sliced into a nonsense label.
    """
    edge = _raw_to_graph_edge(
        {
            "neo_id": 1,
            "rel_type": "CONTRADICTS",
            "source": 1,
            "target": 2,
            "props": {"llm_rationale": {"text": "why"}},
        }
    )
    assert edge.label is None


@pytest.mark.parametrize("rel_type", ["", "UNKNOWN_REL", None])
def test_edge_mapper_falls_back_to_default_type(rel_type):
    """
    Guards against an unrecognised relationship type dropping the edge: it must
    still be returned with type "default" so the graph stays complete.
    """
    edge = _raw_to_graph_edge(
        {"neo_id": 1, "rel_type": rel_type, "source": 1, "target": 2, "props": {}}
    )
    assert edge.type == "default"


def test_node_mapper_uses_label_enum_and_display_fallbacks():
    """
    Guards node display: name, then title, then a truncated text body must be
    used, and an unknown label must not raise.
    """
    named = _raw_to_graph_node({"neo_id": 3, "labels": ["Person"], "props": {"name": "Ada"}})
    assert named.type == "personNode"
    assert named.data.label == "Ada"
    assert named.data.node_type is NodeLabel.PERSON

    titled = _raw_to_graph_node({"neo_id": 4, "labels": ["Source"], "props": {"title": "T"}})
    assert titled.data.label == "T"

    texty = _raw_to_graph_node({"neo_id": 5, "labels": ["Claim"], "props": {"text": "y" * 200}})
    assert len(texty.data.label) == 80

    unknown = _raw_to_graph_node({"neo_id": 6, "labels": ["Weird"], "props": {}})
    assert unknown.data.node_type is NodeLabel.TOPIC
    assert unknown.type == "default"
    assert unknown.data.label == "Unnamed"


@pytest.mark.parametrize(
    "bad_id",
    ["not-a-uuid", "", None, "12345", object(), "00000000-0000-0000-0000-00000000000z"],
)
def test_source_mapper_returns_none_on_bad_uuid(bad_id):
    """
    Guards the contradiction list: one malformed source id used to raise out of
    the whole response. It must return None so the caller can skip the pair.
    """
    assert _raw_to_source_response(bad_id, "https://x", "t", "article", 0.5) is None


def test_source_mapper_builds_a_valid_source():
    """
    Guards the happy path, including defaults for a missing type and the
    timezone-aware retrieval timestamp.
    """
    sid = uuid.uuid4()
    source = _raw_to_source_response(str(sid), "https://example.com/a", "Title", None, 0.7)

    assert source is not None
    assert source.id == sid
    assert source.url == "https://example.com/a"
    assert source.source_type == "article"
    assert source.credibility_score == 0.7
    # M13: no stored timestamp means no timestamp. The API used to stamp
    # datetime.now() here, so the same source reported a different retrieval
    # time on every request.
    assert source.retrieved_at is None


async def test_contradictions_skips_pairs_with_a_bad_source(monkeypatch):
    """
    Guards the end-to-end contradiction list: a pair whose source id is corrupt
    is skipped, and the well-formed pair is still returned.
    """
    good_a, good_b = str(uuid.uuid4()), str(uuid.uuid4())
    rows = [
        {
            "claim_a_id": "a1",
            "claim_a_text": "up",
            "claim_b_id": "b1",
            "claim_b_text": "down",
            "confidence": 0.8,
            "llm_rationale": "they disagree",
            "source_a_id": good_a,
            "source_a_url": "https://a",
            "source_a_title": "A",
            "source_a_type": "article",
            "source_a_credibility": 0.6,
            "source_b_id": good_b,
            "source_b_url": "https://b",
            "source_b_title": "B",
            "source_b_type": "paper",
            "source_b_credibility": 0.9,
        },
        {
            "claim_a_id": "a2",
            "claim_a_text": "x",
            "claim_b_id": "b2",
            "claim_b_text": "y",
            "confidence": 0.3,
            "llm_rationale": None,
            "source_a_id": "broken",
            "source_a_url": "https://c",
            "source_a_title": None,
            "source_a_type": None,
            "source_a_credibility": None,
            "source_b_id": good_b,
            "source_b_url": "https://b",
            "source_b_title": "B",
            "source_b_type": "paper",
            "source_b_credibility": 0.9,
        },
    ]

    async def fake_run_query(cypher, params=None):
        return rows

    monkeypatch.setattr(graph_mod, "run_query", fake_run_query)
    response = await GraphService().get_contradictions("rh-1")

    assert response.total == 1
    assert len(response.pairs) == 1
    assert response.pairs[0].claim_a_id == "a1"
    assert response.pairs[0].source_a.id == uuid.UUID(good_a)


async def test_graph_response_reports_truncation(monkeypatch):
    """
    Guards the silent ``LIMIT`` that made a clipped graph look complete:
    ``truncated`` must be True once any label hits its node cap, and the node
    count must be the number of *distinct* nodes actually returned.

    The fake returns a different ``neo_id`` per label on purpose. The previous
    version of this test returned ids 0..N-1 for *every* label and then asserted
    ``node_count == NODE_LIMIT_PER_LABEL * len(NodeLabel)`` — which only holds if
    duplicate ids are counted once per label, i.e. the test encoded the bug
    (the same entity appearing under two labels would be emitted twice).
    """
    cap = graph_mod.NODE_LIMIT_PER_LABEL
    labels = list(NodeLabel)

    async def fake_run_query(cypher, params=None):
        if "MATCH (n:" not in cypher:
            return []
        # One row per label, each with a globally unique neo id, and one row
        # more than the cap so the truncation branch is taken.
        # The production query writes the label backtick-quoted: MATCH (n:`Topic`)
        label = next((str(lbl.value) for lbl in labels if f"`{lbl.value}`" in cypher), None)
        if label is None:
            return []
        base = labels.index(NodeLabel(label)) * (cap + 1)
        return [
            {"neo_id": base + i, "labels": [label], "props": {"text": f"{label}-{i}"}}
            for i in range(cap + 1)
        ]

    monkeypatch.setattr(graph_mod, "run_query", fake_run_query)
    response = await GraphService().get_react_flow_graph("rh-1")

    assert response.truncated is True
    # Every label is capped, so every label contributes exactly `cap` nodes.
    assert response.node_count == cap * len(labels)
    assert len(response.nodes) == response.node_count
    # The contract that the old fake hid: nodes are distinct entities, not one
    # entity counted once per label.
    assert len({node.id for node in response.nodes}) == response.node_count
