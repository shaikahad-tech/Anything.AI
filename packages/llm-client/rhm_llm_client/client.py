"""
Provider-agnostic chat + embedding client.

Design goals, in order:

1. **One source of truth for the embedding dimension.** The API (read path) and
   the workers (write path) must resolve to the same provider, model and vector
   size or Qdrant will reject every upsert. Both services import this module, so
   there is exactly one resolver.
2. **Any API key works.** No vendor SDK is required. Everything speaks HTTP, so
   OpenAI, Anthropic, Groq, Together, OpenRouter, vLLM, LM Studio, Ollama and
   Gemini's OpenAI-compatible endpoint all work by setting env vars.
3. **Fail loudly and early on misconfiguration**, not halfway through a crawl.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx
import structlog

log = structlog.get_logger(__name__)

ChatProvider = Literal["anthropic", "openai", "ollama"]
EmbedProvider = Literal["voyage", "openai", "ollama"]


class LLMError(RuntimeError):
    """Raised when no provider is configured, or a provider call fails for good."""


class LLMNotConfigured(LLMError):
    """No usable API key / endpoint was found for the requested capability."""


# ---------------------------------------------------------------------------
# Known embedding models -> dimension.
#
# This table is the guard against the original bug, where the collection was
# created at 1024 dims (Voyage) but the fallback embedder returned 1536
# (OpenAI text-embedding-3-small), so every upsert failed at runtime.
# ---------------------------------------------------------------------------

EMBEDDING_DIMENSIONS: dict[str, int] = {
    "voyage-3": 1024,
    "voyage-3-lite": 512,
    "voyage-3-large": 1024,
    "voyage-2": 1024,
    "voyage-large-2": 1536,
    "text-embedding-3-small": 1536,
    "text-embedding-3-large": 3072,
    "text-embedding-ada-002": 1536,
    "nomic-embed-text": 768,
    "mxbai-embed-large": 1024,
    "all-minilm": 384,
    "bge-large-en-v1.5": 1024,
}

DEFAULT_EMBEDDING_MODEL: dict[str, str] = {
    "voyage": "voyage-3",
    "openai": "text-embedding-3-small",
    "ollama": "nomic-embed-text",
}

# Rough USD per 1M tokens, used only for budget reporting. Unknown models cost 0
# so a missing entry never blocks a run.
CHAT_PRICES: dict[str, tuple[float, float]] = {
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-sonnet-4-5": (3.00, 15.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "llama-3.3-70b-versatile": (0.59, 0.79),
    "llama-3.1-8b-instant": (0.05, 0.08),
}


@dataclass(slots=True)
class Completion:
    text: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    raw: dict[str, Any] = field(default_factory=dict)
    #: Which provider served the call (anthropic/openai/ollama). Reported so a
    #: usage hook can label metrics without re-resolving the configuration,
    #: which can change under it (a key rotation, a failover).
    provider: str = ""


# ---------------------------------------------------------------------------
# Usage hook
# ---------------------------------------------------------------------------
#
# Telemetry is deliberately *not* a dependency of this package: it has no
# prometheus_client import and no idea who is listening. Callers that want to
# observe spend install a callback; the workers point it at
# ``workers.observability.record_llm_completion``. A hook that raises is logged
# and swallowed — accounting must never fail a completion that already cost
# money.

UsageHook = Callable[[Completion], None]

_usage_hook: UsageHook | None = None


def set_usage_hook(hook: UsageHook | None) -> None:
    """
    Install the process-wide callback invoked after every successful completion.

    ``None`` removes it. Per-client hooks passed to ``ChatClient``/``SyncChatClient``
    take precedence over this one.
    """
    global _usage_hook
    _usage_hook = hook


def get_usage_hook() -> UsageHook | None:
    """The currently installed process-wide usage hook, if any."""
    return _usage_hook


def _emit_usage(completion: Completion, hook: UsageHook | None = None) -> None:
    """Invoke the usage hook (client-level first, then process-wide), never raising."""
    for candidate in (hook, _usage_hook):
        if candidate is None:
            continue
        try:
            candidate(completion)
        except Exception:
            log.warning("llm.usage_hook_failed", model=completion.model, exc_info=True)
        # Only the first non-None hook runs: a client-level hook is an explicit
        # override, not an addition.
        return


# ---------------------------------------------------------------------------
# Settings resolution
# ---------------------------------------------------------------------------


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _first_set(*names: str) -> str:
    for n in names:
        v = _env(n)
        if v:
            return v
    return ""


def _resolve_chat_provider() -> tuple[ChatProvider, str, str]:
    """Return (provider, api_key, base_url)."""
    forced = _env("LLM_PROVIDER").lower()

    if forced == "anthropic" or (not forced and _env("ANTHROPIC_API_KEY")):
        key = _env("ANTHROPIC_API_KEY")
        if not key:
            raise LLMNotConfigured("LLM_PROVIDER=anthropic but ANTHROPIC_API_KEY is empty")
        return "anthropic", key, _env("ANTHROPIC_BASE_URL", "https://api.anthropic.com")

    if forced == "openai" or (not forced and _env("OPENAI_API_KEY")):
        key = _env("OPENAI_API_KEY")
        if not key:
            raise LLMNotConfigured("LLM_PROVIDER=openai but OPENAI_API_KEY is empty")
        return "openai", key, _env("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")

    if forced == "ollama" or (not forced and _env("OLLAMA_BASE_URL")):
        return "ollama", "", _env("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")

    # Last resort: an OpenAI-compatible endpoint with an unusual key name.
    for alt in ("GROQ_API_KEY", "TOGETHER_API_KEY", "OPENROUTER_API_KEY", "DEEPSEEK_API_KEY"):
        if _env(alt):
            base = _env("OPENAI_BASE_URL")
            if not base:
                raise LLMNotConfigured(
                    f"{alt} is set but OPENAI_BASE_URL is missing. Point it at that "
                    f"provider's OpenAI-compatible endpoint and set LLM_PROVIDER=openai."
                )
            return "openai", _env(alt), base.rstrip("/")

    raise LLMNotConfigured(
        "No LLM configured. Set one of ANTHROPIC_API_KEY, OPENAI_API_KEY, or "
        "OLLAMA_BASE_URL. Any OpenAI-compatible endpoint works: set "
        "OPENAI_API_KEY + OPENAI_BASE_URL + LLM_PROVIDER=openai."
    )


def _resolve_embed_provider() -> tuple[EmbedProvider, str, str]:
    forced = _env("EMBEDDING_PROVIDER").lower()

    if forced == "voyage" or (not forced and _env("VOYAGE_API_KEY")):
        key = _env("VOYAGE_API_KEY")
        if not key:
            raise LLMNotConfigured("EMBEDDING_PROVIDER=voyage but VOYAGE_API_KEY is empty")
        return "voyage", key, _env("VOYAGE_BASE_URL", "https://api.voyageai.com/v1").rstrip("/")

    if forced == "openai" or (not forced and _env("OPENAI_API_KEY")):
        key = _env("OPENAI_API_KEY")
        if not key:
            raise LLMNotConfigured("EMBEDDING_PROVIDER=openai but OPENAI_API_KEY is empty")
        return "openai", key, _env("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")

    if forced == "ollama" or (not forced and _env("OLLAMA_BASE_URL")):
        return "ollama", "", _env("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")

    raise LLMNotConfigured(
        "No embedding provider configured. Set VOYAGE_API_KEY, OPENAI_API_KEY, or "
        "OLLAMA_BASE_URL. Embeddings must be configured before ingestion runs."
    )


def embedding_model() -> str:
    explicit = _env("EMBEDDING_MODEL")
    if explicit:
        return explicit
    provider, _, _ = _resolve_embed_provider()
    return DEFAULT_EMBEDDING_MODEL[provider]


def embedding_dimension() -> int:
    """
    The vector size this deployment writes and reads.

    An explicit EMBEDDING_DIM wins (needed for self-hosted models that are not in
    the table), otherwise it is looked up. If the model is unknown and no
    dimension is pinned, we refuse rather than guess: a wrong guess silently
    breaks every upsert.
    """
    explicit = _env("EMBEDDING_DIM")
    if explicit:
        try:
            return int(explicit)
        except ValueError as exc:
            raise LLMNotConfigured(f"EMBEDDING_DIM={explicit!r} is not an integer") from exc

    model = embedding_model()
    if model in EMBEDDING_DIMENSIONS:
        return EMBEDDING_DIMENSIONS[model]

    raise LLMNotConfigured(
        f"Unknown embedding model {model!r}. Add it to EMBEDDING_DIMENSIONS or set "
        f"EMBEDDING_DIM explicitly to its vector size."
    )


def fast_model() -> str:
    return _env("LLM_MODEL_FAST") or (
        "claude-haiku-4-5" if _env("ANTHROPIC_API_KEY") else _env("LLM_MODEL", "gpt-4o-mini")
    )


def quality_model() -> str:
    return _env("LLM_MODEL_QUALITY") or (
        "claude-sonnet-4-5" if _env("ANTHROPIC_API_KEY") else _env("LLM_MODEL", "gpt-4o-mini")
    )


def _price(model: str) -> tuple[float, float]:
    for key, value in CHAT_PRICES.items():
        if model.startswith(key):
            return value
    return (0.0, 0.0)


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------


class ChatClient:
    """Small async chat client over any supported provider."""

    def __init__(
        self,
        timeout: float = 120.0,
        max_retries: int = 3,
        usage_hook: UsageHook | None = None,
    ) -> None:
        self._timeout = timeout
        self._max_retries = max_retries
        self._usage_hook = usage_hook

    async def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, str]],
        model: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.2,
    ) -> Completion:
        provider, key, base = _resolve_chat_provider()
        model = model or fast_model()
        started = time.perf_counter()

        if provider == "anthropic":
            payload: dict[str, Any] = {
                "model": model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "system": system,
                "messages": messages,
            }
            url = f"{base}/v1/messages"
            headers = {
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            }
        elif provider == "ollama":
            payload = {
                "model": model,
                "stream": False,
                "options": {"temperature": temperature, "num_predict": max_tokens},
                "messages": [{"role": "system", "content": system}, *messages],
            }
            url = f"{base}/api/chat"
            headers = {"content-type": "application/json"}
        else:
            payload = {
                "model": model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "messages": [{"role": "system", "content": system}, *messages],
            }
            url = f"{base}/chat/completions"
            headers = {"Authorization": f"Bearer {key}", "content-type": "application/json"}

        data = await self._post(url, payload, headers)
        latency = int((time.perf_counter() - started) * 1000)

        text, in_tok, out_tok = self._parse_chat(provider, data)
        price_in, price_out = _price(model)
        cost = (in_tok * price_in + out_tok * price_out) / 1_000_000

        log.info(
            "llm.complete",
            provider=provider,
            model=model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=round(cost, 6),
            latency_ms=latency,
        )
        completion = Completion(
            text=text,
            model=model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=cost,
            latency_ms=latency,
            raw=data,
            provider=provider,
        )
        _emit_usage(completion, self._usage_hook)
        return completion

    @staticmethod
    def _parse_chat(provider: str, data: dict[str, Any]) -> tuple[str, int, int]:
        if provider == "anthropic":
            blocks = data.get("content") or []
            text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
            usage = data.get("usage") or {}
            return text, int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))

        if provider == "ollama":
            msg = data.get("message") or {}
            return (
                msg.get("content", ""),
                int(data.get("prompt_eval_count", 0)),
                int(data.get("eval_count", 0)),
            )

        choices = data.get("choices") or []
        if not choices:
            raise LLMError(f"provider returned no choices: {json.dumps(data)[:300]}")
        message = choices[0].get("message") or {}
        usage = data.get("usage") or {}
        return (
            message.get("content") or "",
            int(usage.get("prompt_tokens", 0)),
            int(usage.get("completion_tokens", 0)),
        )

    async def _post(
        self, url: str, payload: dict[str, Any], headers: dict[str, str]
    ) -> dict[str, Any]:
        last: Exception | None = None
        for attempt in range(self._max_retries):
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    resp = await client.post(url, json=payload, headers=headers)
                if resp.status_code in (429, 500, 502, 503, 504):
                    raise LLMError(
                        f"retryable provider status {resp.status_code}: {resp.text[:200]}"
                    )
                if resp.status_code >= 400:
                    # 4xx other than 429 will not fix itself; surface it plainly.
                    raise LLMNotConfigured(
                        f"provider rejected the request ({resp.status_code}): {resp.text[:300]}"
                    )
                return resp.json()
            except (httpx.HTTPError, LLMError) as exc:
                if isinstance(exc, LLMNotConfigured):
                    raise
                last = exc
                if attempt < self._max_retries - 1:
                    await asyncio.sleep(min(2**attempt, 8))
        raise LLMError(f"provider call failed after {self._max_retries} attempts: {last}")


# ---------------------------------------------------------------------------
# Embeddings
# ---------------------------------------------------------------------------


class EmbeddingClient:
    """
    Async embeddings over Voyage, any OpenAI-compatible endpoint, or Ollama.

    ``dimension`` is resolved from the same table the Qdrant collection is
    created from, so read and write can never disagree.
    """

    def __init__(self, timeout: float = 60.0, max_retries: int = 3) -> None:
        self._timeout = timeout
        self._max_retries = max_retries

    @property
    def dimension(self) -> int:
        return embedding_dimension()

    @property
    def model(self) -> str:
        return embedding_model()

    async def embed(self, texts: list[str], *, input_type: str = "document") -> list[list[float]]:
        """
        Embed ``texts``.

        ``input_type`` matters for asymmetric models. Voyage trains separate
        query and document spaces, so embedding a search query with the document
        path measurably hurts recall. OpenAI's models ignore the distinction, so
        the parameter is simply not sent for them.
        """
        if not texts:
            return []
        provider, key, base = _resolve_embed_provider()
        model = self.model

        if provider == "voyage":
            url = f"{base}/embeddings"
            headers = {"Authorization": f"Bearer {key}", "content-type": "application/json"}
            payload: dict[str, Any] = {
                "input": texts,
                "model": model,
                "input_type": input_type,
            }
        elif provider == "ollama":
            return await self._embed_ollama(base, model, texts)
        else:
            url = f"{base}/embeddings"
            headers = {"Authorization": f"Bearer {key}", "content-type": "application/json"}
            payload = {"input": texts, "model": model}

        data = await self._post(url, payload, headers)
        vectors = [item["embedding"] for item in data.get("data", [])]

        self._validate(vectors, model)
        return vectors

    async def embed_query(self, text: str) -> list[float]:
        """Embed a search query in the model's query space."""
        vectors = await self.embed([text], input_type="query")
        return vectors[0]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Embed corpus text in the model's document space."""
        return await self.embed(texts, input_type="document")

    async def _embed_ollama(self, base: str, model: str, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        # Ollama's /api/embeddings takes one input at a time.
        for text in texts:
            data = await self._post(
                f"{base}/api/embeddings",
                {"model": model, "prompt": text},
                {"content-type": "application/json"},
            )
            vectors.append(data["embedding"])
        self._validate(vectors, model)
        return vectors

    def _validate(self, vectors: list[list[float]], model: str) -> None:
        expected = self.dimension
        for v in vectors:
            if len(v) != expected:
                raise LLMError(
                    f"Embedding model {model!r} returned {len(v)} dims but this "
                    f"deployment is configured for {expected}. Fix EMBEDDING_MODEL / "
                    f"EMBEDDING_DIM, and re-create the Qdrant collection at the new size."
                )

    async def _post(
        self, url: str, payload: dict[str, Any], headers: dict[str, str]
    ) -> dict[str, Any]:
        last: Exception | None = None
        for attempt in range(self._max_retries):
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    resp = await client.post(url, json=payload, headers=headers)
                if resp.status_code in (429, 500, 502, 503, 504):
                    raise LLMError(f"retryable embedding status {resp.status_code}")
                if resp.status_code >= 400:
                    raise LLMNotConfigured(
                        f"embedding provider rejected the request ({resp.status_code}): "
                        f"{resp.text[:300]}"
                    )
                return resp.json()
            except (httpx.HTTPError, LLMError) as exc:
                if isinstance(exc, LLMNotConfigured):
                    raise
                last = exc
                if attempt < self._max_retries - 1:
                    await asyncio.sleep(min(2**attempt, 8))
        raise LLMError(f"embedding call failed after {self._max_retries} attempts: {last}")


# ---------------------------------------------------------------------------
# Sync facade for Celery workers
# ---------------------------------------------------------------------------


class SyncChatClient:
    """Blocking wrapper so Celery tasks do not have to manage an event loop."""

    def __init__(self, usage_hook: UsageHook | None = None) -> None:
        self._async = ChatClient(usage_hook=usage_hook)

    def complete(self, **kwargs: Any) -> Completion:
        return asyncio.run(self._async.complete(**kwargs))


class SyncEmbeddingClient:
    def __init__(self) -> None:
        self._async = EmbeddingClient()

    @property
    def dimension(self) -> int:
        return self._async.dimension

    @property
    def model(self) -> str:
        return self._async.model

    def embed(self, texts: list[str], *, input_type: str = "document") -> list[list[float]]:
        return asyncio.run(self._async.embed(texts, input_type=input_type))

    def embed_query(self, text: str) -> list[float]:
        return asyncio.run(self._async.embed_query(text))

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return asyncio.run(self._async.embed_documents(texts))


def describe() -> dict[str, Any]:
    """Resolved configuration, for /health and startup logs."""
    out: dict[str, Any] = {}
    try:
        chat_provider, _, chat_base = _resolve_chat_provider()
        out.update(
            chat_provider=chat_provider,
            chat_base=chat_base,
            chat_model_fast=fast_model(),
        )
    except LLMError as exc:
        out["chat_provider"] = f"unconfigured: {exc}"
    try:
        embed_provider, _, embed_base = _resolve_embed_provider()
        out.update(
            embedding_provider=embed_provider,
            embedding_base=embed_base,
            embedding_model=embedding_model(),
            embedding_dim=embedding_dimension(),
        )
    except LLMError as exc:
        out["embedding_provider"] = f"unconfigured: {exc}"
    return out


__all__ = [
    "ChatClient",
    "Completion",
    "EmbeddingClient",
    "LLMError",
    "LLMNotConfigured",
    "SyncChatClient",
    "SyncEmbeddingClient",
    "UsageHook",
    "describe",
    "embedding_dimension",
    "embedding_model",
    "fast_model",
    "get_usage_hook",
    "quality_model",
    "set_usage_hook",
]
