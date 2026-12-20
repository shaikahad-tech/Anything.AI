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

Tenant isolation and round-trip fixes (audit C1 / M10 / M11 / M12 / M13 / M18):

* **Every write is tenant-scoped.** ``write_node`` and ``write_edge`` refuse to
  run without a ``rabbit_hole_id`` and ``MERGE`` on ``(id, rabbit_hole_id)``, so
  one tenant's node can never be matched — and therefore silently merged into —
  another tenant's node. See ``GRAPH_ID_SCHEME`` below: entity ids *must* be
  minted tenant-scoped by the producer, because a content-derived id shared
  across tenants is exactly the contamination this guards against.
* **``GraphNode.id`` is the application id**, not the Neo4j element id, and edge
  endpoints are emitted from the same source of truth, so ``/graph`` →
  ``/expand`` matches on the same value the expansion worker looks up (``n.id``).
* **Contradiction sources report stored metadata** (``retrieved_at``, ``author``,
  ``published_at``, ``bias_score``) or ``None`` — never a timestamp invented at
  serialisation time.
* **Enum coercions degrade gracefully** instead of raising, so one unrecognised
  stored value cannot 500 a whole response.
* **``normalise_url``** gives the crawler and the unique constraint one canonical
  form for a URL, bounded by ``MAX_URL_LENGTH`` so a huge URL cannot blow the
  btree index row limit.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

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

# ---------------------------------------------------------------------------
# Tenant scoping — the id scheme the producer MUST follow
# ---------------------------------------------------------------------------

TENANT_PROP = "rabbit_hole_id"

GRAPH_ID_SCHEME = """
GRAPH_ID_SCHEME — entity node id format (read this before minting ids)
======================================================================

Every node in the graph belongs to exactly one rabbit hole (tenant). The read
and write paths scope on the ``rabbit_hole_id`` property, and ``write_node`` /
``write_edge`` refuse to operate without it. That is necessary but *not
sufficient*: a content-derived id that is identical across tenants still lets
one tenant's write land on another tenant's node the moment anything matches on
``id`` alone.

Entity ids (``Person`` / ``Organization`` / ``Event``) MUST therefore be minted
tenant-scoped by the producer, using exactly:

    uuid5(NAMESPACE_URL, f"rhm:{rabbit_hole_id}:{label}:{name.lower()}")

i.e. ``uuid.uuid5(uuid.NAMESPACE_URL, "rhm:<rabbit_hole_id>:<Label>:<name.lower()>")``

* ``rabbit_hole_id`` — the tenant, as a canonical lowercase UUID string.
* ``label`` — the exact Neo4j label (``Person``, ``Organization``, ``Event``),
  case as written in ``NodeLabel``.
* ``name`` — the display name, lower-cased and stripped, exactly as stored on
  the node's ``name`` property.

``expected_entity_id()`` computes this value; ``write_node`` rejects an entity
write whose id does not match it (see ``ENFORCE_ENTITY_ID_SCHEME``), so a
producer still minting the old global ``uuid5(rhm:{label}:{name})`` fails loudly
instead of silently sharing a node between tenants.

Claim / Source / Topic ids are already per-tenant (they are UUID primary keys
minted per run), so they are only checked for the presence of
``rabbit_hole_id``.
"""

#: Entity labels whose ids are content-derived and therefore need tenant scoping.
ENTITY_LABELS: frozenset[NodeLabel] = frozenset(
    {NodeLabel.PERSON, NodeLabel.ORGANIZATION, NodeLabel.EVENT}
)

#: When True (default) an entity write whose ``id`` does not match
#: ``GRAPH_ID_SCHEME`` is rejected. Set to False only as a temporary, logged
#: escape hatch while a producer is being migrated — it re-opens the C1 hole.
ENFORCE_ENTITY_ID_SCHEME = True

#: Namespace used for content-derived ids. ``NAMESPACE_URL`` (not DNS) because
#: the input is a URI-shaped composite string.
ENTITY_ID_NAMESPACE = uuid.NAMESPACE_URL

# ---------------------------------------------------------------------------
# URL normalisation (M11 / M18)
# ---------------------------------------------------------------------------

#: Maximum length of a normalised URL. ``normalised_url`` is the indexed column
#: in Postgres (``varchar(2048)`` + a btree unique index), and a btree entry over
#: ~2704 bytes fails with "index row size exceeds maximum", so the column is
#: bounded well below that. Anything longer is replaced by ``OVERLONG_URL_PREFIX``
#: plus a digest of the full normalised form: still deterministic, still unique
#: per distinct URL, still short enough to index.
#:
#: MUST match ``app.db.models.NORMALISED_URL_MAX_LENGTH`` and the
#: ``rhm_normalise_url()`` SQL function in migration 003.
MAX_URL_LENGTH = 2048
OVERLONG_URL_PREFIX = "rhm-overlong:"

#: Query parameters that identify a campaign, not a resource. Stripped during
#: normalisation so ``?utm_source=x`` cannot create a second source row.
TRACKING_QUERY_PARAMS: frozenset[str] = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "igshid",
        "ref_src",
        "ref_url",
        "spm",
        "utm_campaign",
        "utm_content",
        "utm_id",
        "utm_medium",
        "utm_name",
        "utm_source",
        "utm_term",
        "yclid",
    }
)

#: Default ports dropped during normalisation (``https://x:443/`` == ``https://x/``).
DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443}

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


# ---------------------------------------------------------------------------
# Tenant-scoping helpers
# ---------------------------------------------------------------------------


def expected_entity_id(rabbit_hole_id: Any, label: str | NodeLabel, name: str) -> str:
    """
    The one id format an entity node may use.

    ``uuid5(NAMESPACE_URL, f"rhm:{rabbit_hole_id}:{label}:{name.lower()}")``

    Kept here (not in the worker) so the read/write side and the producer cannot
    drift: the worker should import this rather than re-implement it.
    """
    safe = _safe_label(label)
    return str(
        uuid.uuid5(
            ENTITY_ID_NAMESPACE,
            f"rhm:{rabbit_hole_id}:{safe}:{str(name).strip().lower()}",
        )
    )


def _require_tenant(label: str, props: dict[str, Any]) -> str:
    """Return the tenant for a write, raising when it is missing or blank."""
    value = props.get(TENANT_PROP)
    tenant = "" if value is None else str(value).strip()
    if not tenant:
        raise ValueError(
            f"Refusing to write a `{label}` node/edge without a non-empty "
            f"'{TENANT_PROP}' property: every graph write is tenant-scoped "
            "(audit C1). Pass the rabbit hole id in props."
        )
    return tenant


def _assert_entity_id_scheme(label: str, props: dict[str, Any]) -> None:
    """
    Reject an entity write whose id is not tenant-scoped (audit C1).

    A content-derived id with no tenant component merges one tenant's entity
    into another's. This is a runtime assertion, not a comment, because the
    constraint can only be enforced on the producer's side.
    """
    if label not in ENTITY_LABELS:
        return
    name = props.get("name")
    node_id = str(props.get("id") or "")
    if not isinstance(name, str) or not name.strip():
        log.warning("graph.entity_write_without_name", label=label, node_id=node_id)
        return
    wanted = expected_entity_id(props.get(TENANT_PROP), label, name)
    if node_id != wanted:
        message = (
            f"Refusing non-tenant-scoped id for `{label}` {name!r}: got {node_id!r}, "
            f"expected {wanted!r}. Entity ids must be minted as "
            'uuid5(NAMESPACE_URL, f"rhm:{rabbit_hole_id}:{label}:{name.lower()}") '
            "— see GRAPH_ID_SCHEME."
        )
        if ENFORCE_ENTITY_ID_SCHEME:
            raise ValueError(message)
        log.warning("graph.entity_id_scheme_mismatch", label=label, detail=message)


# ---------------------------------------------------------------------------
# URL normalisation
# ---------------------------------------------------------------------------


def normalise_url(raw: str | None) -> str:
    """
    Canonical form of a URL, used for the ``(rabbit_hole_id, normalised_url)``
    unique constraint (audit M11) and to bound the indexed column (M18).

    Rule, applied in this order:

    1. strip surrounding whitespace;
    2. strip the fragment (``#...``);
    3. lower-case the scheme and the host; keep userinfo, path and query case;
    4. drop a default port (``:80`` for http, ``:443`` for https);
    5. drop tracking query parameters (``TRACKING_QUERY_PARAMS``) and keep the
       rest in their original order;
    6. strip one trailing slash from the path (``/a/`` -> ``/a``; a bare ``/``
       becomes empty);
    7. if the result is longer than ``MAX_URL_LENGTH``, replace it with
       ``rhm-overlong:<sha256 of the full normalised form>``.

    Non-absolute inputs (no scheme/netloc) are lower-cased and returned, so the
    function is total and never raises.
    """
    text = (raw or "").strip()
    if not text:
        return ""
    text = text.split("#", 1)[0]

    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:  # malformed port / netloc — fall back to the raw form
        return _bound_url(text.lower())

    if not parts.scheme or not parts.netloc:
        return _bound_url(text.lower())

    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if not host:
        return _bound_url(text.lower())

    netloc = host
    if port is not None and port != DEFAULT_PORTS.get(scheme):
        netloc = f"{host}:{port}"
    if parts.username:
        userinfo = parts.username
        if parts.password:
            userinfo = f"{userinfo}:{parts.password}"
        netloc = f"{userinfo}@{netloc}"

    path = parts.path
    if path == "/":
        path = ""
    elif path.endswith("/"):
        path = path[:-1]

    query = urlencode(
        [
            (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if key.lower() not in TRACKING_QUERY_PARAMS
        ]
    )

    result = f"{scheme}://{netloc}{path}"
    if query:
        result = f"{result}?{query}"
    return _bound_url(result)


def _bound_url(url: str) -> str:
    """Cap the length of a normalised URL so the btree index cannot overflow."""
    if len(url) <= MAX_URL_LENGTH:
        return url
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    return f"{OVERLONG_URL_PREFIX}{digest}"


# ---------------------------------------------------------------------------
# Enum coercions — degrade, never raise (audit M10)
# ---------------------------------------------------------------------------


def _coerce_node_label(value: Any) -> NodeLabel:
    """Unknown labels degrade to ``Topic`` (mirrors ``SourceResponse._coerce_source_type``)."""
    try:
        return NodeLabel(str(value))
    except ValueError:
        log.warning("graph.unknown_node_label", value=str(value))
        return NodeLabel.TOPIC


def _coerce_source_type(value: Any) -> SourceType:
    """Unknown source types degrade to ``article`` rather than 500ing the response."""
    try:
        return SourceType(str(value or SourceType.ARTICLE.value))
    except ValueError:
        log.warning("graph.unknown_source_type", value=str(value))
        return SourceType.ARTICLE


def _as_datetime(value: Any) -> datetime | None:
    """Coerce a Neo4j temporal (or a stored string) to ``datetime``; else ``None``."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    to_native = getattr(value, "to_native", None)
    if callable(to_native):
        native = to_native()
        return native if isinstance(native, datetime) else None
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _node_ref(props_id: Any, neo_id: Any) -> str:
    """
    The application id of a node, falling back to the Neo4j element id.

    Single source of truth for ``GraphNode.id`` and for ``GraphEdge.source`` /
    ``GraphEdge.target`` — that is what keeps the two sides consistent (M12).
    """
    if props_id is not None and str(props_id).strip():
        return str(props_id)
    return "" if neo_id is None else str(neo_id)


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
            # Both endpoint ids are returned: the application `id` property (what
            # the expansion worker matches on) and the element id (fallback).
            """
            MATCH (a)-[r]->(b)
            WHERE a.rabbit_hole_id = $rabbit_hole_id
              AND b.rabbit_hole_id = $rabbit_hole_id
            RETURN id(r) AS neo_id, type(r) AS rel_type,
                   a.id AS source_app_id, id(a) AS source_neo_id,
                   b.id AS target_app_id, id(b) AS target_neo_id,
                   properties(r) AS props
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
            # Source metadata is read from the Source node and passed through, so
            # retrieved_at / author / published_at / bias_score are the stored
            # values (or None) instead of being invented per request (M13).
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
                   sa.retrieved_at AS source_a_retrieved_at,
                   sa.author AS source_a_author,
                   sa.published_at AS source_a_published_at,
                   sa.bias_score AS source_a_bias,
                   sb.id AS source_b_id, sb.url AS source_b_url,
                   sb.title AS source_b_title, sb.source_type AS source_b_type,
                   sb.credibility_score AS source_b_credibility,
                   sb.retrieved_at AS source_b_retrieved_at,
                   sb.author AS source_b_author,
                   sb.published_at AS source_b_published_at,
                   sb.bias_score AS source_b_bias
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
                retrieved_at=r.get("source_a_retrieved_at"),
                author=r.get("source_a_author"),
                published_at=r.get("source_a_published_at"),
                bias_score=r.get("source_a_bias"),
            )
            source_b = _raw_to_source_response(
                r["source_b_id"],
                r["source_b_url"],
                r["source_b_title"],
                r["source_b_type"],
                r["source_b_credibility"],
                retrieved_at=r.get("source_b_retrieved_at"),
                author=r.get("source_b_author"),
                published_at=r.get("source_b_published_at"),
                bias_score=r.get("source_b_bias"),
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
        """
        Upsert a node by ``(id, rabbit_hole_id)``. Idempotent via MERGE.

        Both keys are required. Matching on ``id`` alone let a content-derived
        entity id (which is the same in every tenant) resolve to whichever
        tenant's node happened to exist first, merging the two graphs together
        (audit C1).
        """
        safe = _safe_label(label)
        node_id = props.get("id")
        if not node_id:
            raise ValueError("write_node requires an 'id' property")
        _require_tenant(safe, props)
        _assert_entity_id_scheme(safe, props)
        await run_query(
            f"MERGE (n:`{safe}` {{id: $id, {TENANT_PROP}: $rabbit_hole_id}}) SET n += $props",
            {
                "id": node_id,
                "rabbit_hole_id": props[TENANT_PROP],
                "props": props,
            },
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
        """
        Upsert a directed edge between two existing nodes.

        ``props`` must carry ``rabbit_hole_id``: both endpoint MATCHes are scoped
        by it, so an edge can only ever join two nodes of the same tenant.
        """
        s_label = _safe_label(src_label)
        d_label = _safe_label(dst_label)
        rel = _safe_rel(rel_type)
        edge_props = dict(props or {})
        tenant = _require_tenant(rel, edge_props)
        await run_query(
            f"""
            MATCH (a:`{s_label}` {{id: $src_id, {TENANT_PROP}: $rabbit_hole_id}})
            MATCH (b:`{d_label}` {{id: $dst_id, {TENANT_PROP}: $rabbit_hole_id}})
            MERGE (a)-[r:`{rel}`]->(b)
            SET r += $props
            """,
            {
                "src_id": src_id,
                "dst_id": dst_id,
                "rabbit_hole_id": tenant,
                "props": edge_props,
            },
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

    display = props.get("name") or props.get("title") or str(props.get("text", ""))[:80]
    return GraphNode(
        # The application id, not the element id: /expand looks the node up by
        # its `id` property, so returning the element id here broke the round
        # trip with "entity_not_found" on every expand (M12).
        id=_node_ref(props.get("id"), r.get("neo_id")),
        type=_NODE_TYPE_MAP.get(label, "default"),
        data=GraphNodeData(
            label=str(display or "Unnamed"),
            node_type=_coerce_node_label(label),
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

    # Endpoints use exactly the same id resolution as GraphNode.id, so every
    # edge points at a node that exists in the same response.
    source = _node_ref(r.get("source_app_id", r.get("source")), r.get("source_neo_id"))
    target = _node_ref(r.get("target_app_id", r.get("target")), r.get("target_neo_id"))
    return GraphEdge(
        id=_node_ref(props.get("id"), r.get("neo_id")),
        source=source,
        target=target,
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
    *,
    retrieved_at: Any = None,
    author: Any = None,
    published_at: Any = None,
    bias_score: Any = None,
) -> SourceResponse | None:
    """
    Map a raw Source row to ``SourceResponse``.

    Metadata that is not stored comes back as ``None``. ``retrieved_at`` used to
    be stamped with ``datetime.now(UTC)`` here, so the same source reported a
    different retrieval time on every request (M13).
    """
    parsed = _uuid_or_none(source_id)
    if parsed is None:
        log.warning("graph.bad_source_id", source_id=source_id)
        return None
    return SourceResponse(
        id=parsed,
        url=str(url or ""),
        source_type=_coerce_source_type(source_type),
        title=title,
        author=author,
        published_at=_as_datetime(published_at),
        credibility_score=credibility,
        bias_score=bias_score,
        retrieved_at=_as_datetime(retrieved_at),
    )
