/**
 * API contract types — a hand-maintained mirror of
 * packages/shared-types/rhm_shared_types/models.py.
 *
 * Field names, nullability and enum members match the Pydantic models exactly;
 * if the backend model changes, this file is the only place the frontend needs
 * to follow.
 */

export const SOURCE_TYPES = ['article', 'reddit', 'youtube', 'paper'] as const;
export type SourceType = (typeof SOURCE_TYPES)[number];

export const JOB_STATUSES = ['pending', 'running', 'completed', 'failed'] as const;
export type JobStatus = (typeof JOB_STATUSES)[number];

export const NODE_LABELS = [
  'Topic',
  'Source',
  'Claim',
  'Person',
  'Organization',
  'Event',
] as const;
export type NodeLabel = (typeof NODE_LABELS)[number];

export const EDGE_TYPES = ['contradiction', 'support', 'temporal', 'default'] as const;
export type EdgeType = (typeof EDGE_TYPES)[number];

export type ExportFormat = 'json' | 'obsidian' | 'pdf';
export type NarrativeType = 'narrative' | 'devils_advocate';

export interface SourceResponse {
  id: string;
  url: string;
  source_type: SourceType;
  title?: string | null;
  author?: string | null;
  published_at?: string | null;
  credibility_score?: number | null;
  bias_score?: number | null;
  retrieved_at?: string | null;
}

export interface RabbitHoleResponse {
  id: string;
  topic: string;
  depth: number;
  source_types: SourceType[];
  status: JobStatus;
  created_at: string;
  updated_at: string;
  node_count: number;
  edge_count: number;
  source_count: number;
}

export interface RabbitHoleCreate {
  topic: string;
  depth: number;
  source_types: SourceType[];
}

export interface GraphNodeData {
  label: string;
  node_type: NodeLabel;
  properties: Record<string, unknown>;
  confidence?: number | null;
  credibility_score?: number | null;
}

export interface GraphNode {
  id: string;
  type: string;
  data: GraphNodeData;
  position?: { x: number; y: number } | null;
}

export interface GraphEdge {
  id: string;
  source: string;
  target: string;
  type: EdgeType;
  data: Record<string, unknown>;
  label?: string | null;
  animated: boolean;
}

export interface GraphResponse {
  nodes: GraphNode[];
  edges: GraphEdge[];
  node_count: number;
  edge_count: number;
  truncated: boolean;
}

export interface TimelineEvent {
  id: string;
  title: string;
  date_start?: string | null;
  date_end?: string | null;
  description?: string | null;
  claim_ids: string[];
  source_ids: string[];
}

export interface TimelineResponse {
  events: TimelineEvent[];
}

export interface ContradictionPair {
  claim_a_id: string;
  claim_b_id: string;
  claim_a_text: string;
  claim_b_text: string;
  confidence: number;
  llm_rationale: string;
  source_a: SourceResponse;
  source_b: SourceResponse;
}

export interface ContradictionsResponse {
  pairs: ContradictionPair[];
  total: number;
}

export interface ChatMessage {
  role: 'user' | 'assistant';
  content: string;
}

export interface ChatRequest {
  rabbit_hole_id: string;
  message: string;
  conversation_id?: string | null;
  history?: ChatMessage[];
}

export interface Citation {
  claim_id: string;
  verified: boolean;
  source_url?: string | null;
}

export interface ChatResponse {
  answer: string;
  sources: SourceResponse[];
  claim_ids: string[];
  conversation_id: string;
  citations: Citation[];
}

export interface NarrativeResponse {
  text: string;
  type: NarrativeType;
}

export interface ExportResponse {
  download_url: string;
  expires_at: string;
}

export interface CredibilityBreakdown {
  domain_reputation?: number | null;
  corroboration_count?: number | null;
  recency?: number | null;
  author_history?: number | null;
}

export interface CredibilityResponse {
  source_id: string;
  url: string;
  source_type: SourceType;
  credibility_score?: number | null;
  bias_score?: number | null;
  retrieved_at?: string | null;
  breakdown: CredibilityBreakdown;
}

/**
 * One subsystem probe, exactly as `api/app/main.py::_check` builds it.
 *
 * `error` is a human-readable string only when `ok` is false; `detail` is free
 * form (the LLM probe puts `{provider, model}` there).
 */
export interface HealthCheck {
  ok: boolean;
  required: boolean;
  error?: string | null;
  detail?: unknown;
}

/**
 * `GET /health` — note the path: it is registered on the app root, *not* under
 * the `/api/v1` router prefix, and it is unauthenticated by design.
 *
 * The endpoint deliberately no longer reports the auth mode (audit C4) and
 * never had a top-level `neo4j` boolean — both live in `checks` now.
 */
export interface HealthResponse {
  status: 'ok' | 'degraded' | 'error';
  service: string;
  version: string;
  environment: string;
  required: string[];
  optional: string[];
  checks: Record<string, HealthCheck>;
  /** `checks["llm"].detail`, or `{}` when the probe returned nothing. */
  llm: Record<string, unknown>;
}

/* -------------------------------------------------------------------------- */
/* WebSocket envelopes                                                        */
/* -------------------------------------------------------------------------- */

export interface WsEnvelope {
  type: string;
  rabbit_hole_id: string;
  payload: Record<string, unknown>;
  timestamp: string;
}

export interface WsNodeAdded {
  id: string;
  type: string;
  label: string;
  node_type?: NodeLabel;
}

export interface WsEdgeAdded {
  source: string;
  target: string;
  type: string;
  confidence: number;
  rationale: string;
}

export interface WsJobProgress {
  stage: string;
  status: string;
}
