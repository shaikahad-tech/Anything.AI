"""Provider-agnostic LLM + embedding client shared by the API and the workers."""

from .client import (
    ChatClient,
    Completion,
    EmbeddingClient,
    LLMError,
    LLMNotConfigured,
    SyncChatClient,
    SyncEmbeddingClient,
    describe,
    embedding_dimension,
    embedding_model,
    fast_model,
    quality_model,
)

__all__ = [
    "ChatClient",
    "Completion",
    "EmbeddingClient",
    "LLMError",
    "LLMNotConfigured",
    "SyncChatClient",
    "SyncEmbeddingClient",
    "describe",
    "embedding_dimension",
    "embedding_model",
    "fast_model",
    "quality_model",
]
