"""
LLM client tests — embedding dimension resolution and provider selection.

The embedding dimension is the value Qdrant creates its collection at, so if the
read path and the write path ever disagree, every upsert is rejected. These tests
pin the single resolver that both services import, with no network access: only
environment parsing and the dimension table are exercised.

Each test names the defect it protects against.
"""

from __future__ import annotations

import pytest

from rhm_llm_client import (
    EmbeddingClient,
    LLMError,
    LLMNotConfigured,
    SyncEmbeddingClient,
    describe,
    embedding_dimension,
    embedding_model,
)
from rhm_llm_client.client import (
    EMBEDDING_DIMENSIONS,
    _resolve_chat_provider,
    _resolve_embed_provider,
)

# Every env var the resolver reads. Cleared before each test so the result does
# not depend on the ambient environment.
ENV_VARS = [
    "LLM_PROVIDER",
    "LLM_MODEL",
    "LLM_MODEL_FAST",
    "LLM_MODEL_QUALITY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OLLAMA_BASE_URL",
    "GROQ_API_KEY",
    "TOGETHER_API_KEY",
    "OPENROUTER_API_KEY",
    "DEEPSEEK_API_KEY",
    "VOYAGE_API_KEY",
    "VOYAGE_BASE_URL",
    "EMBEDDING_PROVIDER",
    "EMBEDDING_MODEL",
    "EMBEDDING_DIM",
]


@pytest.fixture
def clean_env(monkeypatch):
    """Remove every relevant variable, then let the test set only what it needs."""
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


# ---------------------------------------------------------------------------
# embedding_dimension
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("text-embedding-3-small", 1536),
        ("text-embedding-3-large", 3072),
        ("voyage-3", 1024),
        ("voyage-3-lite", 512),
        ("nomic-embed-text", 768),
        ("all-minilm", 384),
    ],
)
def test_embedding_dimension_is_looked_up_for_known_models(clean_env, model, expected):
    """
    Guards the original dimension mismatch: the Qdrant collection was created at
    1024 dims (Voyage) while the fallback embedder returned 1536 (OpenAI), so
    every write failed at runtime. The table lookup must be exact.
    """
    clean_env.setenv("EMBEDDING_PROVIDER", "openai")
    clean_env.setenv("OPENAI_API_KEY", "test-key")
    clean_env.setenv("EMBEDDING_MODEL", model)

    assert embedding_dimension() == expected


def test_every_tabled_model_has_a_positive_dimension(clean_env):
    """
    Guards a typo in the table: a zero or negative dimension would create a
    broken collection rather than fail loudly.
    """
    for model, dim in EMBEDDING_DIMENSIONS.items():
        assert isinstance(dim, int) and dim > 0, model
        clean_env.setenv("EMBEDDING_PROVIDER", "openai")
        clean_env.setenv("OPENAI_API_KEY", "k")
        clean_env.setenv("EMBEDDING_MODEL", model)
        assert embedding_dimension() == dim


def test_explicit_dimension_wins(clean_env):
    """
    Guards self-hosted models that are not in the table: EMBEDDING_DIM must be
    honoured so a custom vector size can be used without patching the package.
    """
    clean_env.setenv("EMBEDDING_PROVIDER", "openai")
    clean_env.setenv("OPENAI_API_KEY", "k")
    clean_env.setenv("EMBEDDING_MODEL", "my-self-hosted-model")
    clean_env.setenv("EMBEDDING_DIM", "2048")

    assert embedding_dimension() == 2048


def test_explicit_dimension_overrides_a_known_model(clean_env):
    """
    Guards the precedence order: an operator who pins the dimension must not be
    overruled by the table lookup.
    """
    clean_env.setenv("EMBEDDING_PROVIDER", "openai")
    clean_env.setenv("OPENAI_API_KEY", "k")
    clean_env.setenv("EMBEDDING_MODEL", "text-embedding-3-small")
    clean_env.setenv("EMBEDDING_DIM", "1024")

    assert embedding_dimension() == 1024


def test_non_integer_dimension_is_rejected(clean_env):
    """
    Guards a garbage EMBEDDING_DIM silently becoming a default: a bad value must
    fail at startup, not half way through an ingest.
    """
    clean_env.setenv("EMBEDDING_DIM", "one-thousand")
    with pytest.raises(LLMNotConfigured):
        embedding_dimension()


def test_unknown_model_without_a_pinned_dimension_is_refused(clean_env):
    """
    Guards guessing: an unknown model must raise rather than fall back to a
    plausible-looking size, because a wrong guess silently breaks every upsert.
    """
    clean_env.setenv("EMBEDDING_PROVIDER", "openai")
    clean_env.setenv("OPENAI_API_KEY", "k")
    clean_env.setenv("EMBEDDING_MODEL", "totally-unknown-model")

    with pytest.raises(LLMNotConfigured) as excinfo:
        embedding_dimension()
    assert "totally-unknown-model" in str(excinfo.value)


@pytest.mark.parametrize(
    ("provider", "expected_model", "expected_dim"),
    [
        ("openai", "text-embedding-3-small", 1536),
        ("voyage", "voyage-3", 1024),
        ("ollama", "nomic-embed-text", 768),
    ],
)
def test_dimension_follows_the_default_model_for_each_provider(
    clean_env, provider, expected_model, expected_dim
):
    """
    Guards provider/dimension drift: with no explicit model, the provider's
    default model and its dimension must agree, for every provider.
    """
    clean_env.setenv("EMBEDDING_PROVIDER", provider)
    clean_env.setenv("OPENAI_API_KEY", "k")
    clean_env.setenv("VOYAGE_API_KEY", "k")

    assert embedding_model() == expected_model
    assert embedding_dimension() == expected_dim


def test_embedding_client_reports_the_shared_dimension(clean_env):
    """
    Guards the read/write agreement: the client the workers use must report the
    same dimension the collection is created at.
    """
    clean_env.setenv("EMBEDDING_PROVIDER", "openai")
    clean_env.setenv("OPENAI_API_KEY", "k")
    clean_env.setenv("EMBEDDING_MODEL", "text-embedding-3-large")

    assert EmbeddingClient().dimension == embedding_dimension() == 3072
    assert SyncEmbeddingClient().dimension == 3072


# ---------------------------------------------------------------------------
# Chat provider resolution
# ---------------------------------------------------------------------------


def test_chat_provider_requires_some_configuration(clean_env):
    """
    Guards a half-configured deployment failing late: with nothing set the error
    must be actionable and raised up front, not on the first request.
    """
    with pytest.raises(LLMNotConfigured) as excinfo:
        _resolve_chat_provider()
    assert "ANTHROPIC_API_KEY" in str(excinfo.value)
    assert "OPENAI_API_KEY" in str(excinfo.value)


@pytest.mark.parametrize(
    ("env", "provider", "key", "base"),
    [
        (
            {"ANTHROPIC_API_KEY": "sk-ant"},
            "anthropic",
            "sk-ant",
            "https://api.anthropic.com",
        ),
        (
            {"OPENAI_API_KEY": "sk-oai"},
            "openai",
            "sk-oai",
            "https://api.openai.com/v1",
        ),
        ({"OLLAMA_BASE_URL": "http://localhost:11434"}, "ollama", "", "http://localhost:11434"),
    ],
)
def test_chat_provider_is_detected_from_the_environment(clean_env, env, provider, key, base):
    """
    Guards provider detection: whichever key is present must select the matching
    provider, so any vendor can be used without a code change.
    """
    for name, value in env.items():
        clean_env.setenv(name, value)

    assert _resolve_chat_provider() == (provider, key, base)


def test_anthropic_key_wins_over_openai_when_both_are_present(clean_env):
    """
    Guards a non-deterministic provider choice when two keys are set: the
    documented precedence (Anthropic first) must hold.
    """
    clean_env.setenv("ANTHROPIC_API_KEY", "sk-ant")
    clean_env.setenv("OPENAI_API_KEY", "sk-oai")

    assert _resolve_chat_provider()[0] == "anthropic"


@pytest.mark.parametrize("forced", ["anthropic", "openai"])
def test_forcing_a_provider_without_its_key_raises(clean_env, forced):
    """
    Guards a silent fallback to a different provider: an explicit
    LLM_PROVIDER with no matching key is a configuration error, not a cue to try
    something else.
    """
    clean_env.setenv("LLM_PROVIDER", forced)
    clean_env.setenv("GROQ_API_KEY", "gsk-x")  # some key exists, but not the forced one

    with pytest.raises(LLMNotConfigured):
        _resolve_chat_provider()


def test_forced_provider_overrides_an_ambient_key(clean_env):
    """
    Guards the override: an operator forcing ollama must not silently be routed
    to a cloud provider just because an OpenAI key happens to be exported.
    """
    clean_env.setenv("LLM_PROVIDER", "ollama")
    clean_env.setenv("OPENAI_API_KEY", "sk-oai")
    clean_env.setenv("OLLAMA_BASE_URL", "http://box:11434")

    assert _resolve_chat_provider() == ("ollama", "", "http://box:11434")


def test_alternate_key_without_a_base_url_is_refused(clean_env):
    """
    Guards a Groq/Together key being used against api.openai.com: an
    OpenAI-compatible third-party key is useless without OPENAI_BASE_URL, so the
    error must say so instead of producing 401s at runtime.
    """
    clean_env.setenv("GROQ_API_KEY", "gsk-x")

    with pytest.raises(LLMNotConfigured) as excinfo:
        _resolve_chat_provider()
    assert "OPENAI_BASE_URL" in str(excinfo.value)


def test_alternate_key_with_a_base_url_uses_an_openai_compatible_client(clean_env):
    """
    Guards third-party support: a Groq key plus a base URL must resolve to the
    OpenAI-compatible path with that key.
    """
    clean_env.setenv("GROQ_API_KEY", "gsk-x")
    clean_env.setenv("OPENAI_BASE_URL", "https://api.groq.com/openai/v1")

    assert _resolve_chat_provider() == (
        "openai",
        "gsk-x",
        "https://api.groq.com/openai/v1",
    )


def test_base_urls_are_normalised(clean_env):
    """
    Guards double slashes in request URLs, which some gateways reject.
    """
    clean_env.setenv("OPENAI_API_KEY", "sk-oai")
    clean_env.setenv("OPENAI_BASE_URL", "https://gateway.example.com/v1/")

    assert _resolve_chat_provider()[2] == "https://gateway.example.com/v1"


# ---------------------------------------------------------------------------
# Embed provider resolution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "provider", "base"),
    [
        ({"VOYAGE_API_KEY": "vk"}, "voyage", "https://api.voyageai.com/v1"),
        ({"OPENAI_API_KEY": "sk"}, "openai", "https://api.openai.com/v1"),
        ({"OLLAMA_BASE_URL": "http://localhost:11434"}, "ollama", "http://localhost:11434"),
    ],
)
def test_embed_provider_is_detected_from_the_environment(clean_env, env, provider, base):
    """
    Guards embedding provider detection, which is resolved separately from chat:
    a deployment may chat with Anthropic and embed with OpenAI.
    """
    for name, value in env.items():
        clean_env.setenv(name, value)

    resolved_provider, _, resolved_base = _resolve_embed_provider()
    assert (resolved_provider, resolved_base) == (provider, base)


def test_embed_provider_prefers_voyage_then_openai(clean_env):
    """
    Guards the documented precedence for embeddings.
    """
    clean_env.setenv("VOYAGE_API_KEY", "vk")
    clean_env.setenv("OPENAI_API_KEY", "sk")
    assert _resolve_embed_provider()[0] == "voyage"


def test_embed_provider_without_configuration_raises(clean_env):
    """
    Guards ingestion starting without embeddings configured, which used to fail
    deep inside a Celery task with an opaque error.
    """
    with pytest.raises(LLMNotConfigured):
        _resolve_embed_provider()


def test_llm_not_configured_is_an_llm_error(clean_env):
    """
    Guards the exception hierarchy the RAG service relies on: LLMNotConfigured
    must be catchable as LLMError, while the RAG layer still re-raises it
    distinctly from a provider outage.
    """
    assert issubclass(LLMNotConfigured, LLMError)
    assert issubclass(LLMError, RuntimeError)


# ---------------------------------------------------------------------------
# describe() — the health payload
# ---------------------------------------------------------------------------


def test_describe_reports_unconfigured_providers_without_raising(clean_env):
    """
    Guards /health: an unconfigured deployment must still produce a payload that
    says what is missing, instead of the endpoint 500ing.
    """
    payload = describe()

    assert payload["chat_provider"].startswith("unconfigured")
    assert payload["embedding_provider"].startswith("unconfigured")


def test_describe_reports_the_resolved_configuration(clean_env):
    """
    Guards a health payload that hides the resolved model, which makes dimension
    mismatches impossible to diagnose in production.
    """
    clean_env.setenv("OPENAI_API_KEY", "sk-oai")
    clean_env.setenv("EMBEDDING_PROVIDER", "openai")
    clean_env.setenv("EMBEDDING_MODEL", "text-embedding-3-small")

    payload = describe()

    assert payload["chat_provider"] == "openai"
    assert payload["embedding_provider"] == "openai"
    assert payload["embedding_model"] == "text-embedding-3-small"
    assert payload["embedding_dim"] == 1536
