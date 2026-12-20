"""
Graph service — the Neo4j read/write layer.

Fixes over the original:

* **Label and relationship names are validated against the enums** before they
  are interpolated into Cypher. The old code documented "labels come from internal
  enums" but performed no check, so any future caller passing a request field
  straight through would have produced Cypher injection. ``_safe_label`` and
  ``_safe_rel`` now make that impossible.
* **The graph query is label-anchored.** ``MATCH (n) WHERE n.rabbit_hole_id = $x``
  cannot use an index — Neo4j needs a label to pick one — so it scanned every node
  in the database. The query now runs once per known label, each of which is
  indexed on ``rabbit_hole_id``.
* **Truncation is reported.** Silent ``LIMIT 1000`` made a large graph look
  complete; ``GraphResponse.truncated`` now says otherwise.
* **``None[:60]`` no longer crashes** the contradiction edge mapper.
* **``datetime.utcnow()`` is gone** in favour of timezone-aware UTC.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import structlog

from app.db.neo4j_client import run_query
from rhm_shared_types.models import (
    ContradictionPair,
    ContradictionsResponse,
    EdgeType,
    GraphEdge,
    GraphNode,
    GraphNodeData,
    GraphResponse,
    NodeLabel,
    SourceResponse,
    SourceType,
    TimelineEvent,
    TimelineResponse,
)

log = structlog.get_logger(__name__)

NODE_LIMIT_PER_LABEL = 1500
EDGE_LIMIT = 3000
CONTRADICTION_LIMIT = 200

_NODE_TYPE_MAP: dict[str, str] = {
    "Topic": "topicNode",
    "Source": "sourceNode",
    "Claim": "claimNode",
    "Person": "personNode",
    "Organization": "orgNode",
    "Event": "eventNode",
}

_EDGE_TYPE_MAP: dict[str, str] = {
    "CONTRADICTS": "contradiction",
    "SUPPORTS": "support",
    "PRECEDES": "temporal",
}


# ---------------------------------------------------------------------------
# Injection guards
# ---------------------------------------------------------------------------


def _safe_label(label: str | NodeLabel) -> str:
    value = label.value if isinstance(label, NodeLabel) else str(label)
    if value not in NodeLabel._value2member_map_:
        raise ValueError(f"Refusing to use unknown node label: {value!r}")
    return value


def _safe_rel(rel_type: str | EdgeType) -> str:
    value = rel_type.value if isinstance(rel_type, EdgeType) else str(rel_type)
    if value not in EdgeType._value2member_map_:
        raise ValueError(f"Refusing to use unknown relationship type: {value!r}")
    return value


def _now() -> datetime:
    return datetime.now(UTC)


def _uuid_or_none(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value)) if value else None
    except (ValueError, AttributeError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class GraphService:
    async def get_react_flow_graph(self, rabbit_hole_id: str) -> GraphResponse:
        """Return the full graph for a rabbit hole in React Flow shape."""
        nodes: list[GraphNode] = []
        truncated = False

        for label in NodeLabel:
            rows = await run_query(
                # The label is a literal from our own enum, validated above —
                # never user input. Everything else is a parameter.
                f"""
                MATCH (n:`{_safe_label(label)}`)
                WHERE n.rabbit_hole_id = $rabbit_hole_id
                RETURN id(n) AS neo_id, labels(n) AS labels, properties(n) AS props
                LIMIT $limit
                """,
                {"rabbit_hole_id": rabbit_hole_id, "limit": NODE_LIMIT_PER_LABEL + 1},
            )
            if len(rows) > NODE_LIMIT_PER_LABEL:
                rows = rows[:NODE_LIMIT_PER_LABEL]
                truncated = True
            nodes.extend(_raw_to_graph_node(r) for r in rows)

        edges_raw = await run_query(
            """
            MATCH (a)-[r]->(b)
            WHERE a.rabbit_hole_id = $rabbit_hole_id
              AND b.rabbit_hole_id = $rabbit_hole_id
            RETURN id(r) AS neo_id, type(r) AS rel_type,
                   id(a) AS source, id(b) AS target, properties(r) AS props
            LIMIT $limit
            """,
            {"rabbit_hole_id": rabbit_hole_id, "limit": EDGE_LIMIT + 1},
        )
        if len(edges_raw) > EDGE_LIMIT:
            edges_raw = edges_raw[:EDGE_LIMIT]
            truncated = True

        edges = [_raw_to_graph_edge(r) for r in edges_raw]

        return GraphResponse(
            nodes=nodes,
            edges=edges,
            node_count=len(nodes),
            edge_count=len(edges),
            truncated=truncated,
        )

    async def get_timeline(self, rabbit_hole_id: str) -> TimelineResponse:
        rows = await run_query(
            """
            MATCH (e:Event)
            WHERE e.rabbit_hole_id = $rabbit_hole_id
            OPTIONAL MATCH (c:Claim)-[:MENTIONS]->(e)
            OPTIONAL MATCH (s:Source)-[:CONTAINS_CLAIM]->(c)
            WITH e, collect(DISTINCT c.id) AS claim_ids,
                 collect(DISTINCT s.id) AS source_ids
            RETURN e.id AS id, e.title AS title, e.date_start AS date_start,
                   e.date_end AS date_end, e.description AS description,
                   claim_ids, source_ids
            ORDER BY e.date_start ASC
            """,
            {"rabbit_hole_id": rabbit_hole_id},
        )
        events = [
            TimelineEvent(
                id=str(r["id"]),
                title=r["title"] or "Untitled event",
                date_start=_iso(r["date_start"]),
                date_end=_iso(r["date_end"]),
                description=r["description"],
                claim_ids=[c for c in (r["claim_ids"] or []) if c],
                source_ids=[s for s in (r["source_ids"] or []) if s],
            )
            for r in rows
        ]
        return TimelineResponse(events=events)

    async def get_contradictions(self, rabbit_hole_id: str) -> ContradictionsResponse:
        rows = await run_query(
            """
            MATCH (a:Claim)-[r:CONTRADICTS]->(b:Claim)
            WHERE a.rabbit_hole_id = $rabbit_hole_id
              AND b.rabbit_hole_id = $rabbit_hole_id
            MATCH (sa:Source)-[:CONTAINS_CLAIM]->(a)
            MATCH (sb:Source)-[:CONTAINS_CLAIM]->(b)
            WITH a, b, r, sa, sb
            ORDER BY coalesce(r.confidence, 0.0) DESC
            WITH a, b, r, collect(sa)[0] AS sa, collect(sb)[0] AS sb
            RETURN a.id AS claim_a_id, a.text AS claim_a_text,
                   b.id AS claim_b_id, b.text AS claim_b_text,
                   coalesce(r.confidence, 0.0) AS confidence,
                   coalesce(r.llm_rationale, '') AS llm_rationale,
                   sa.id AS source_a_id, sa.url AS source_a_url,
                   sa.title AS source_a_title, sa.source_type AS source_a_type,
                   sa.credibility_score AS source_a_credibility,
                   sb.id AS source_b_id, sb.url AS source_b_url,
                   sb.title AS source_b_title, sb.source_type AS source_b_type,
                   sb.credibility_score AS source_b_credibility
            ORDER BY confidence DESC
            LIMIT $limit
            """,
            {"rabbit_hole_id": rabbit_hole_id, "limit": CONTRADICTION_LIMIT},
        )

        pairs: list[ContradictionPair] = []
        for r in rows:
            source_a = _raw_to_source_response(
                r["source_a_id"],
                r["source_a_url"],
                r["source_a_title"],
                r["source_a_type"],
                r["source_a_credibility"],
            )
            source_b = _raw_to_source_response(
                r["source_b_id"],
                r["source_b_url"],
                r["source_b_title"],
                r["source_b_type"],
                r["source_b_credibility"],
            )
            if source_a is None or source_b is None:
                continue
            pairs.append(
                ContradictionPair(
                    claim_a_id=str(r["claim_a_id"]),
                    claim_b_id=str(r["claim_b_id"]),
                    claim_a_text=r["claim_a_text"] or "",
                    claim_b_text=r["claim_b_text"] or "",
                    confidence=float(r["confidence"] or 0.0),
                    llm_rationale=r["llm_rationale"] or "",
                    source_a=source_a,
                    source_b=source_b,
                )
            )
        return ContradictionsResponse(pairs=pairs, total=len(pairs))

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    async def write_node(self, label: str | NodeLabel, props: dict[str, Any]) -> None:
        """Upsert a node by its ``id`` property. Idempotent via MERGE."""
        safe = _safe_label(label)
        node_id = props.get("id")
        if not node_id:
            raise ValueError("write_node requires an 'id' property")
        await run_query(
            f"MERGE (n:`{safe}` {{id: $id}}) SET n += $props",
            {"id": node_id, "props": props},
        )

    async def write_edge(
        self,
        src_id: str,
        src_label: str | NodeLabel,
        dst_id: str,
        dst_label: str | NodeLabel,
        rel_type: str | EdgeType,
        props: dict[str, Any] | None = None,
    ) -> None:
        """Upsert a directed edge between two existing nodes."""
        s_label = _safe_label(src_label)
        d_label = _safe_label(dst_label)
        rel = _safe_rel(rel_type)
        await run_query(
            f"""
            MATCH (a:`{s_label}` {{id: $src_id}})
            MATCH (b:`{d_label}` {{id: $dst_id}})
            MERGE (a)-[r:`{rel}`]->(b)
            SET r += $props
            """,
            {"src_id": src_id, "dst_id": dst_id, "props": props or {}},
        )

    async def enforce_claim_provenance(self, claim_id: str) -> bool:
        """
        Hard invariant: every Claim must have at least one CONTAINS_CLAIM edge.

        Returns False when the claim is orphaned, so the caller can delete it.
        This is now actually called by the extraction worker; previously it was
        defined and never invoked anywhere in the codebase.
        """
        rows = await run_query(
            """
            MATCH (s:Source)-[:CONTAINS_CLAIM]->(c:Claim {id: $claim_id})
            RETURN count(s) AS cnt
            """,
            {"claim_id": claim_id},
        )
        return bool(rows and int(rows[0]["cnt"]) > 0)

    async def prune_orphan_claims(self, rabbit_hole_id: str) -> int:
        rows = await run_query(
            """
            MATCH (c:Claim)
            WHERE c.rabbit_hole_id = $rabbit_hole_id
              AND NOT (:Source)-[:CONTAINS_CLAIM]->(c)
            WITH c, count(c) AS ignored
            DETACH DELETE c
            RETURN count(*) AS deleted
            """,
            {"rabbit_hole_id": rabbit_hole_id},
        )
        return int(rows[0]["deleted"]) if rows else 0


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _raw_to_graph_node(r: dict[str, Any]) -> GraphNode:
    labels = r.get("labels") or []
    props = r.get("props") or {}
    label = labels[0] if labels else "Unknown"
    try:
        node_type = NodeLabel(label)
    except ValueError:
        node_type = NodeLabel.TOPIC

    display = props.get("name") or props.get("title") or str(props.get("text", ""))[:80]
    return GraphNode(
        id=str(r["neo_id"]),
        type=_NODE_TYPE_MAP.get(label, "default"),
        data=GraphNodeData(
            label=str(display or "Unnamed"),
            node_type=node_type,
            properties=props,
            confidence=props.get("confidence"),
            credibility_score=props.get("credibility_score"),
        ),
    )


def _raw_to_graph_edge(r: dict[str, Any]) -> GraphEdge:
    rel_type = str(r.get("rel_type") or "")
    props = r.get("props") or {}
    label = None
    if rel_type == "CONTRADICTS":
        rationale = props.get("llm_rationale")
        if isinstance(rationale, str) and rationale:
            label = rationale[:60]
    return GraphEdge(
        id=str(r["neo_id"]),
        source=str(r["source"]),
        target=str(r["target"]),
        type=_EDGE_TYPE_MAP.get(rel_type, "default"),
        data=props,
        label=label,
        animated=rel_type == "CONTRADICTS",
    )


def _raw_to_source_response(
    source_id: Any,
    url: Any,
    title: Any,
    source_type: Any,
    credibility: Any,
) -> SourceResponse | None:
    parsed = _uuid_or_none(source_id)
    if parsed is None:
        log.warning("graph.bad_source_id", source_id=source_id)
        return None
    try:
        parsed_type = SourceType(str(source_type or "article"))
    except ValueError:
        parsed_type = SourceType.ARTICLE
    return SourceResponse(
        id=parsed,
        url=str(url or ""),
        source_type=parsed_type,
        title=title,
        credibility_score=credibility,
        retrieved_at=_now(),
    )
