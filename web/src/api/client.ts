import type {
  ChatRequest,
  ChatResponse,
  ContradictionsResponse,
  CredibilityResponse,
  ExportFormat,
  ExportResponse,
  GraphResponse,
  HealthResponse,
  NarrativeResponse,
  RabbitHoleCreate,
  RabbitHoleResponse,
  TimelineResponse,
} from './types';

const DEFAULT_BASE = 'http://localhost:8000';
const TOKEN_KEY = 'rhm_token';

/** Base URL for REST + WS, without a trailing slash. */
export function apiBase(): string {
  const raw = import.meta.env.VITE_API_BASE;
  const base = typeof raw === 'string' && raw.trim().length > 0 ? raw.trim() : DEFAULT_BASE;
  return base.replace(/\/+$/, '');
}

export function authToken(): string | null {
  try {
    const token = window.localStorage.getItem(TOKEN_KEY);
    return token && token.length > 0 ? token : null;
  } catch {
    // Storage can be blocked (private mode, embedded webviews); the backend
    // falls back to a dev user when the header is absent.
    return null;
  }
}

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;

  constructor(status: number, detail: string) {
    super(detail);
    this.name = 'ApiError';
    this.status = status;
    this.detail = detail;
  }
}

type RequestOptions = {
  method?: 'GET' | 'POST' | 'DELETE';
  body?: unknown;
  signal?: AbortSignal;
  /**
   * Skip the `/api/v1` prefix. `/health` is registered on the app root
   * (`api/app/main.py`), outside every router that carries the prefix, so
   * requesting `/api/v1/health` 404s.
   */
  root?: boolean;
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

function detailFrom(payload: unknown, fallback: string): string {
  if (isRecord(payload)) {
    const detail = payload['detail'];
    if (typeof detail === 'string' && detail.trim().length > 0) return detail;
    if (Array.isArray(detail)) {
      // FastAPI validation errors arrive as a list of {loc, msg}.
      const parts = detail
        .map((item) => (isRecord(item) && typeof item['msg'] === 'string' ? item['msg'] : null))
        .filter((part): part is string => part !== null);
      if (parts.length > 0) return parts.join('. ');
    }
  }
  return fallback;
}

async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { method = 'GET', body, signal, root = false } = options;
  const url = root ? `${apiBase()}${path}` : `${apiBase()}/api/v1${path}`;
  const headers = new Headers({ Accept: 'application/json' });
  const token = authToken();
  if (token) headers.set('Authorization', `Bearer ${token}`);
  if (body !== undefined) headers.set('Content-Type', 'application/json');

  let response: Response;
  try {
    response = await fetch(url, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal,
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error;
    throw new ApiError(0, `Cannot reach the API at ${apiBase()}. Is the backend running?`);
  }

  if (response.status === 204) return undefined as T;

  const text = await response.text();
  let payload: unknown = null;
  if (text.length > 0) {
    try {
      payload = JSON.parse(text) as unknown;
    } catch {
      payload = null;
    }
  }

  if (!response.ok) {
    throw new ApiError(
      response.status,
      detailFrom(payload, `Request failed with status ${response.status}.`),
    );
  }

  return payload as T;
}

function q(value: string): string {
  return encodeURIComponent(value);
}

export const api = {
  /** `GET /health` is on the app root, not under `/api/v1`. */
  health(signal?: AbortSignal): Promise<HealthResponse> {
    return request<HealthResponse>('/health', { signal, root: true });
  },

  listHoles(signal?: AbortSignal): Promise<RabbitHoleResponse[]> {
    return request<RabbitHoleResponse[]>('/rabbitholes', { signal });
  },

  getHole(id: string, signal?: AbortSignal): Promise<RabbitHoleResponse> {
    return request<RabbitHoleResponse>(`/rabbitholes/${q(id)}`, { signal });
  },

  createHole(input: RabbitHoleCreate, signal?: AbortSignal): Promise<RabbitHoleResponse> {
    return request<RabbitHoleResponse>('/rabbitholes', { method: 'POST', body: input, signal });
  },

  deleteHole(id: string, signal?: AbortSignal): Promise<void> {
    return request<void>(`/rabbitholes/${q(id)}`, { method: 'DELETE', signal });
  },

  getGraph(id: string, signal?: AbortSignal): Promise<GraphResponse> {
    return request<GraphResponse>(`/rabbitholes/${q(id)}/graph`, { signal });
  },

  getTimeline(id: string, signal?: AbortSignal): Promise<TimelineResponse> {
    return request<TimelineResponse>(`/rabbitholes/${q(id)}/timeline`, { signal });
  },

  getContradictions(id: string, signal?: AbortSignal): Promise<ContradictionsResponse> {
    return request<ContradictionsResponse>(`/rabbitholes/${q(id)}/contradictions`, { signal });
  },

  expand(id: string, nodeId: string, depth: number, signal?: AbortSignal): Promise<void> {
    return request<void>(`/rabbitholes/${q(id)}/expand`, {
      method: 'POST',
      body: { node_id: nodeId, depth },
      signal,
    });
  },

  narrative(id: string, signal?: AbortSignal): Promise<NarrativeResponse> {
    return request<NarrativeResponse>(`/rabbitholes/${q(id)}/narrative`, {
      method: 'POST',
      body: {},
      signal,
    });
  },

  devilsAdvocate(id: string, signal?: AbortSignal): Promise<NarrativeResponse> {
    return request<NarrativeResponse>(`/rabbitholes/${q(id)}/devils-advocate`, {
      method: 'POST',
      body: {},
      signal,
    });
  },

  chat(input: ChatRequest, signal?: AbortSignal): Promise<ChatResponse> {
    return request<ChatResponse>('/chat', { method: 'POST', body: input, signal });
  },

  exportHole(id: string, format: ExportFormat, signal?: AbortSignal): Promise<ExportResponse> {
    return request<ExportResponse>(`/export/${q(id)}`, {
      method: 'POST',
      body: { format },
      signal,
    });
  },

  credibility(sourceId: string, signal?: AbortSignal): Promise<CredibilityResponse> {
    return request<CredibilityResponse>(`/sources/${q(sourceId)}/credibility`, { signal });
  },
};

export type Api = typeof api;
