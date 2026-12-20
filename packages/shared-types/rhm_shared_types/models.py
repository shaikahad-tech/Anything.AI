"""
Shared Pydantic models — the single source of truth for the API contract.

Both the FastAPI gateway and the Celery workers import from here, so a change
to a payload shape is a type error in one place instead of a runtime surprise
in two services.

Install:  pip install -e packages/shared-types
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, field_validator

# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class SourceType(str, Enum):
    ARTICLE = "article"
    REDDIT = "reddit"
    YOUTUBE = "youtube"
    PAPER = "paper"


class JobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class NodeLabel(str, Enum):
    """Node labels as they exist in Neo4j. Values match the label names."""

    TOPIC = "Topic"
    SOURCE = "Source"
    CLAIM = "Claim"
    PERSON = "Person"
    ORGANIZATION = "Organization"
    EVENT = "Event"


class EdgeType(str, Enum):
    """Relationship types as they exist in Neo4j."""

    CONTAINS_CLAIM = "CONTAINS_CLAIM"
    CONTRADICTS = "CONTRADICTS"
    SUPPORTS = "SUPPORTS"
    MENTIONS = "MENTIONS"
    AFFILIATED_WITH = "AFFILIATED_WITH"
    PRECEDES = "PRECEDES"
    INVOLVES = "INVOLVES"
    CITES = "CITES"


class ExportFormat(str, Enum):
    JSON = "json"
    OBSIDIAN = "obsidian"
    PDF = "pdf"


class NarrativeType(str, Enum):
    NARRATIVE = "narrative"
    DEVILS_ADVOCATE = "devils_advocate"


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


class SourceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    url: str
    source_type: SourceType = SourceType.ARTICLE
    title: str | None = None
    author: str | None = None
    published_at: datetime | None = None
    credibility_score: float | None = None
    bias_score: float | None = None
    retrieved_at: datetime | None = None

    @field_validator("source_type", mode="before")
    @classmethod
    def _coerce_source_type(cls, v: object) -> object:
        """Unknown stored values degrade to 'article' rather than raising mid-response."""
        if isinstance(v, str) and v not in SourceType._value2member_map_:
            return SourceType.ARTICLE.value
        return v


class CredibilityBreakdown(BaseModel):
    domain_reputation: float | None = None
    corroboration_count: int | None = None
    recency: float | None = None
    author_history: float | None = None


class CredibilityResponse(BaseModel):
    source_id: uuid.UUID
    url: str
    source_type: SourceType
    credibility_score: float | None = None
    bias_score: float | None = None
    retrieved_at: datetime | None = None
    breakdown: CredibilityBreakdown = Field(default_factory=CredibilityBreakdown)


# ---------------------------------------------------------------------------
# Rabbit holes
# ---------------------------------------------------------------------------


class RabbitHoleCreate(BaseModel):
    topic: str = Field(min_length=2, max_length=500)
    depth: int = Field(default=2, ge=1, le=3)
    source_types: list[SourceType] = Field(
        default_factory=lambda: [SourceType.ARTICLE], min_length=1
    )

    @field_validator("topic", mode="before")
    @classmethod
    def _strip_topic(cls, v: object) -> object:
        """
        Strip BEFORE the length bounds are applied.

        With a default-mode validator the bounds ran first, so " a " satisfied
        min_length=2 and was then stored as the one-character topic "a".
        """
        if isinstance(v, str):
            stripped = v.strip()
            if not stripped:
                raise ValueError("topic must not be blank")
            return stripped
        return v


class RabbitHoleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    topic: str
    depth: int
    source_types: list[SourceType]
    status: JobStatus
    created_at: datetime
    updated_at: datetime
    node_count: int = 0
    edge_count: int = 0
    source_count: int = 0


class ExpandNodeRequest(BaseModel):
    node_id: str = Field(min_length=1, max_length=256)
    depth: int = Field(default=1, ge=1, le=2)


# ---------------------------------------------------------------------------
# Graph (React Flow shape)
# ---------------------------------------------------------------------------


class GraphNodeData(BaseModel):
    label: str
    node_type: NodeLabel
    properties: dict = Field(default_factory=dict)
    confidence: float | None = None
    credibility_score: float | None = None


class GraphNode(BaseModel):
    id: str
    type: str
    data: GraphNodeData
    position: dict[str, float] | None = None


class GraphEdge(BaseModel):
    id: str
    source: str
    target: str
    type: str = "default"
    data: dict = Field(default_factory=dict)
    label: str | None = None
    animated: bool = False


class GraphResponse(BaseModel):
    nodes: list[GraphNode] = Field(default_factory=list)
    edges: list[GraphEdge] = Field(default_factory=list)
    node_count: int = 0
    edge_count: int = 0
    truncated: bool = False


# ---------------------------------------------------------------------------
# Timeline
# ---------------------------------------------------------------------------


class TimelineEvent(BaseModel):
    id: str
    title: str
    date_start: str | None = None
    date_end: str | None = None
    description: str | None = None
    claim_ids: list[str] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list)


class TimelineResponse(BaseModel):
    events: list[TimelineEvent] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Contradictions
# ---------------------------------------------------------------------------


class ContradictionPair(BaseModel):
    claim_a_id: str
    claim_b_id: str
    claim_a_text: str
    claim_b_text: str
    confidence: float = 0.0
    llm_rationale: str = ""
    source_a: SourceResponse
    source_b: SourceResponse


class ContradictionsResponse(BaseModel):
    pairs: list[ContradictionPair] = Field(default_factory=list)
    total: int = 0


# ---------------------------------------------------------------------------
# Chat / RAG
# ---------------------------------------------------------------------------


class ChatMessage(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str


class ChatRequest(BaseModel):
    rabbit_hole_id: uuid.UUID
    message: str = Field(min_length=1, max_length=4000)
    conversation_id: uuid.UUID | None = None
    history: list[ChatMessage] = Field(default_factory=list, max_length=20)


class Citation(BaseModel):
    """A claim the answer leaned on, and whether the citation actually checks out."""

    claim_id: str
    verified: bool
    source_url: str | None = None


class ChatResponse(BaseModel):
    answer: str
    sources: list[SourceResponse] = Field(default_factory=list)
    claim_ids: list[str] = Field(default_factory=list)
    conversation_id: uuid.UUID
    citations: list[Citation] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Narrative
# ---------------------------------------------------------------------------


class NarrativeResponse(BaseModel):
    text: str
    type: NarrativeType


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


class ExportRequest(BaseModel):
    format: ExportFormat = ExportFormat.JSON


class ExportResponse(BaseModel):
    download_url: str
    expires_at: datetime


# ---------------------------------------------------------------------------
# WebSocket envelope
# ---------------------------------------------------------------------------


class WSEvent(BaseModel):
    type: str
    rabbit_hole_id: str
    payload: dict = Field(default_factory=dict)
    timestamp: str = ""


__all__ = [
    "ChatMessage",
    "ChatRequest",
    "ChatResponse",
    "Citation",
    "ContradictionPair",
    "ContradictionsResponse",
    "CredibilityBreakdown",
    "CredibilityResponse",
    "EdgeType",
    "ExpandNodeRequest",
    "ExportFormat",
    "ExportRequest",
    "ExportResponse",
    "GraphEdge",
    "GraphNode",
    "GraphNodeData",
    "GraphResponse",
    "JobStatus",
    "NarrativeResponse",
    "NarrativeType",
    "NodeLabel",
    "RabbitHoleCreate",
    "RabbitHoleResponse",
    "SourceResponse",
    "SourceType",
    "TimelineEvent",
    "TimelineResponse",
    "WSEvent",
]
